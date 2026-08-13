"""
LangGraph Agent Runtime
基于 LangGraph StateGraph 的 Agent 编排运行时，支持 Checkpoint 持久化

设计原则：
- 继承 AgentRuntime 复用所有辅助方法（_find_orchestrator, _build_llm_instance, _build_orchestrator_tools,
  _execute_tool, _execute_tool_calls_parallel, _should_transfer_to_human 等）
- 仅替换 process_message / process_message_stream 中的手写 for 循环为 StateGraph
- 保持与原有逻辑完全一致的行为（转人工关键词检测、最多8轮、并行工具调用、推理内容补丁等）
"""

import logging
import time
from typing import AsyncGenerator, Annotated, Any, Literal, TypedDict, cast

from langgraph.graph import StateGraph, END, START
from langgraph.graph.state import CompiledStateGraph
from langgraph.graph.message import add_messages
from langgraph.checkpoint.base import BaseCheckpointSaver
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.runnables import RunnableConfig
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.runtime.runtime import AgentRuntime, MAX_ORCHESTRATOR_LOOPS
from app.agents.runtime.reasoning_patch import apply_reasoning_content_patch
from app.agents.runtime.context import AgentContext
from app.services.agent_log_service import agent_log_service

apply_reasoning_content_patch()

logger = logging.getLogger(__name__)


# ============================================================================
# State Definition
# ============================================================================

class OrchestratorState(TypedDict):
    """LangGraph 编排器状态
    
    messages 使用 add_messages reducer，自动处理消息追加和 ToolMessage 匹配。
    """
    messages: Annotated[list[BaseMessage], add_messages]
    loop_count: int
    should_transfer: bool
    transfer_reason: str
    conversation_id: str


# ============================================================================
# LangGraph Agent Runtime
# ============================================================================

class LangGraphAgentRuntime(AgentRuntime):
    """基于 LangGraph StateGraph 的 Agent 编排运行时
    
    继承 AgentRuntime 以复用所有辅助方法，仅将手写 for 循环替换为 StateGraph 编排。
    支持通过 checkpointer 实现对话状态的 PostgreSQL 持久化。
    """

    def __init__(self, db: AsyncSession, checkpointer: BaseCheckpointSaver | None = None):
        super().__init__(db)
        self._checkpointer = checkpointer
        self._graph = self._build_graph()

    # ------------------------------------------------------------------
    # Graph Construction
    # ------------------------------------------------------------------

    def _build_graph(self) -> CompiledStateGraph:
        """构建 LangGraph StateGraph
        
        图结构:
            START → agent_node → [conditional]
                        ├── tool_calls → tools_node → agent_node
                        └── no_tool_calls / max_loops / transfer → END
        """
        workflow = StateGraph(OrchestratorState)

        workflow.add_node("agent", self._agent_node)
        workflow.add_node("tools", self._tools_node)

        workflow.add_edge(START, "agent")
        workflow.add_conditional_edges(
            "agent",
            self._should_continue,
            {
                "tools": "tools",
                "__end__": END,
            },
        )
        workflow.add_edge("tools", "agent")

        if self._checkpointer:
            return workflow.compile(checkpointer=self._checkpointer)
        return workflow.compile()

    # ------------------------------------------------------------------
    # Graph Nodes
    # ------------------------------------------------------------------

    async def _agent_node(self, state: OrchestratorState) -> dict:
        """Agent 节点：调用 LLM
        
        与原始 AgentRuntime.process_message 中的 LLM 调用逻辑完全一致：
        - 在最后 2 轮时追加警告提示
        - 绑定 tools 调用 LLM
        - 记录 llm_call 日志
        """
        loop_count = state.get("loop_count", 0)
        conversation_id = state.get("conversation_id", "")
        messages = list(state["messages"])

        orchestrator = self._orchestrator
        if not orchestrator:
            return {"loop_count": loop_count, "conversation_id": conversation_id}

        llm = self._llm
        if not llm:
            return {"loop_count": loop_count, "conversation_id": conversation_id}

        tools = self._tools

        # 最后 2 轮追加警告（与原始逻辑一致）
        if loop_count >= MAX_ORCHESTRATOR_LOOPS - 2:
            messages.append(
                SystemMessage(content="上下文轮次即将达到上限，请尽快给出最终回复，避免再次调用工具。")
            )

        try:
            llm_start = time.time()
            if tools:
                llm_with_tools = llm.bind_tools(cast("list[dict[str, Any]]", tools))
                response = await llm_with_tools.ainvoke(messages)
            else:
                response = await llm.ainvoke(messages)
            llm_duration_ms = int((time.time() - llm_start) * 1000)

            await agent_log_service.write_log(
                conversation_id=conversation_id,
                agent_id=orchestrator.id,
                agent_name=orchestrator.name,
                operation_type="llm_call",
                operation_detail={
                    "loop_count": loop_count + 1,
                    "has_tool_calls": bool(response.tool_calls),
                    "model": orchestrator.model_config.model_id if orchestrator.model_config else None,
                },
                duration_ms=llm_duration_ms,
            )
        except Exception as e:
            logger.error(f"LLM invocation error: {e}")
            return {
                "messages": [],
                "loop_count": loop_count,
                "should_transfer": False,
                "conversation_id": conversation_id,
            }

        return {
            "messages": [response],
            "loop_count": loop_count + 1,
            "should_transfer": False,
            "conversation_id": conversation_id,
        }

    async def _tools_node(self, state: OrchestratorState) -> dict:
        """工具节点：执行工具调用
        
        与原始 AgentRuntime 中的工具执行逻辑完全一致：
        - 全部只读工具 → 并行执行（asyncio.gather）
        - 包含非只读工具 → 串行执行
        - 检测 transfer_to_human
        - 处理 call_subagent_* 和 use_skill_* 等特殊工具
        - 记录 tool_call 日志
        """
        messages = state["messages"]
        conversation_id = state.get("conversation_id", "")
        orchestrator = self._orchestrator
        if not orchestrator or not messages:
            return {"should_transfer": False, "conversation_id": conversation_id}

        last_message = messages[-1]
        if not isinstance(last_message, AIMessage) or not last_message.tool_calls:
            return {"should_transfer": False, "conversation_id": conversation_id}

        tool_calls = last_message.tool_calls
        reasoning_content = last_message.additional_kwargs.get("reasoning_content", None)

        # 判断是否可并行执行（全部只读 + 多个工具调用）
        parallel_results = await self._execute_tool_calls_parallel(
            orchestrator, tool_calls, self._tools, conversation_id
        )

        tool_messages: list[ToolMessage] = []
        should_transfer = False
        transfer_reason = ""

        if parallel_results is not None:
            # 并行执行结果
            for tc, tool_result in parallel_results:
                tool_name = tc["name"]
                if tool_name == "transfer_to_human":
                    should_transfer = True
                    transfer_reason = tc.get("args", {}).get("reason", "")
                tool_messages.append(
                    ToolMessage(
                        content=str(tool_result),
                        tool_call_id=tc["id"],
                        name=tool_name,
                    )
                )
        else:
            # 串行执行
            for tc in tool_calls:
                tool_name = tc["name"]
                tool_args = tc.get("args", {})
                tool_start = time.time()
                tool_result = await self._execute_tool(
                    orchestrator, tool_name, tool_args, conversation_id, tools=self._tools
                )
                tool_duration_ms = int((time.time() - tool_start) * 1000)

                if tool_name == "transfer_to_human":
                    await agent_log_service.write_log(
                        conversation_id=conversation_id,
                        agent_id=orchestrator.id,
                        agent_name=orchestrator.name,
                        operation_type="human_transfer",
                        operation_detail={
                            "reason": tool_args.get("reason", ""),
                            "source": "llm_judgment",
                        },
                        duration_ms=tool_duration_ms,
                    )
                    should_transfer = True
                    transfer_reason = tool_args.get("reason", "")
                else:
                    await agent_log_service.write_log(
                        conversation_id=conversation_id,
                        agent_id=orchestrator.id,
                        agent_name=orchestrator.name,
                        operation_type="tool_call",
                        operation_detail={
                            "tool_name": tool_name,
                            "tool_args": tool_args,
                            "result_preview": str(tool_result)[:200],
                        },
                        duration_ms=tool_duration_ms,
                    )

                tool_messages.append(
                    ToolMessage(
                        content=str(tool_result),
                        tool_call_id=tc["id"],
                        name=tool_name,
                    )
                )

        return {
            "messages": tool_messages,
            "should_transfer": should_transfer,
            "transfer_reason": transfer_reason,
            "conversation_id": conversation_id,
        }

    # ------------------------------------------------------------------
    # Conditional Edge
    # ------------------------------------------------------------------

    def _should_continue(self, state: OrchestratorState) -> Literal["tools", "__end__"]:
        """条件边：决定继续调用工具还是结束
        
        判断逻辑（与原始 for 循环退出条件一致）:
        1. should_transfer → 结束（转人工）
        2. loop_count >= MAX_ORCHESTRATOR_LOOPS → 结束（达到上限）
        3. 最后一条消息有 tool_calls → 继续调用工具
        4. 否则 → 结束（LLM 返回了文本回复）
        """
        if state.get("should_transfer"):
            return "__end__"

        if state.get("loop_count", 0) >= MAX_ORCHESTRATOR_LOOPS:
            return "__end__"

        messages = state.get("messages", [])
        if not messages:
            return "__end__"

        last_message = messages[-1]
        if isinstance(last_message, AIMessage) and last_message.tool_calls:
            return "tools"

        return "__end__"

    # ------------------------------------------------------------------
    # Public API: process_message (non-streaming)
    # ------------------------------------------------------------------

    async def process_message(
        self,
        conversation_id: str,
        user_content: str,
        channel: str = "web",
    ) -> str:
        """处理消息（非流式）— 使用 LangGraph StateGraph 编排
        
        与原始 AgentRuntime.process_message 行为完全一致。
        """
        # 1. 查找编排器
        orchestrator = await self._find_orchestrator(channel)
        if not orchestrator:
            return "系统尚未配置智能体，请联系管理员。"

        # 保存为实例变量供 graph nodes 使用
        self._orchestrator = orchestrator

        # 2. 记录编排日志
        dispatch_start = time.time()
        await agent_log_service.write_log(
            conversation_id=conversation_id,
            agent_id=orchestrator.id,
            agent_name=orchestrator.name,
            operation_type="orchestrator_dispatch",
            operation_detail={"user_content": user_content, "channel": channel},
        )

        # 3. 检查转人工关键词（与原始逻辑一致）
        should_transfer, reason, detail = self._should_transfer_to_human(orchestrator, user_content)
        if should_transfer:
            await agent_log_service.write_log(
                conversation_id=conversation_id,
                agent_id=orchestrator.id,
                agent_name=orchestrator.name,
                operation_type="human_transfer",
                operation_detail={"reason": reason, "detail": detail, "source": "transfer_keywords"},
            )
            return "__TRANSFER_TO_HUMAN__"

        # 4. 构建 LLM 实例
        llm = await self._build_llm_instance(orchestrator)
        if not llm:
            return "系统智能体模型配置异常，请联系管理员。"

        self._llm = llm

        # 5. 构建工具列表
        tools = await self._build_orchestrator_tools(orchestrator)
        self._tools = tools

        # 6. 构建 System Prompt（与原始逻辑一致）
        context = AgentContext(
            base_prompt=orchestrator.system_prompt
            or "你是一个专业的智能客服编排器。你的职责是理解用户的问题，调用合适的子智能体来处理，或直接回复用户。",
            channel=channel,
        )
        for agent_skill in orchestrator.skills:
            skill = agent_skill.skill
            if skill and skill.is_active():
                desc = skill.description or skill.display_name or skill.name
                context.skill_metadata.append(f"- {skill.name}: {desc}")

        for tool_def in tools:
            func_info = tool_def.get("function", {})
            tool_name = func_info.get("name", "")
            tool_desc = func_info.get("description", "")
            if tool_name:
                readonly_mark = " [只读]" if tool_def.get("is_readonly") else ""
                destructive_mark = " [需谨慎]" if tool_def.get("is_destructive") else ""
                context.tool_descriptions.append(
                    f"- {tool_name}: {tool_desc}{readonly_mark}{destructive_mark}"
                )

        system_prompt = context.build_system_prompt()

        # 7. 构建初始状态并运行 StateGraph
        initial_state: OrchestratorState = {
            "messages": [
                SystemMessage(content=system_prompt),
                HumanMessage(content=user_content),
            ],
            "loop_count": 0,
            "should_transfer": False,
            "transfer_reason": "",
            "conversation_id": conversation_id,
        }

        config: RunnableConfig = {"configurable": {"thread_id": conversation_id}}

        try:
            final_state = await self._graph.ainvoke(initial_state, config)
        except Exception as e:
            logger.error(f"Graph execution error: {e}")
            return "抱歉，系统暂时无法处理您的消息，请稍后再试。"

        # 8. 检查是否转人工
        if final_state.get("should_transfer"):
            return "__TRANSFER_TO_HUMAN__"

        # 9. 提取最终回复
        messages = final_state.get("messages", [])
        final_response = ""

        # 找到最后一条 AIMessage 的 content
        for msg in reversed(messages):
            if isinstance(msg, AIMessage) and msg.content:
                final_response = msg.content if isinstance(msg.content, str) else str(msg.content)
                break

        if not final_response:
            # LLM 首轮调用失败或未返回有效回复
            if final_state.get("loop_count", 0) == 0:
                return "抱歉，系统暂时无法处理您的消息，请稍后再试。"
            final_response = "抱歉，我暂时无法给出明确的答复，请稍后再试。"

        # 10. 检查是否达到最大循环（与原始 else 分支一致）
        if final_state.get("loop_count", 0) >= MAX_ORCHESTRATOR_LOOPS:
            await agent_log_service.write_log(
                conversation_id=conversation_id,
                agent_id=orchestrator.id,
                agent_name=orchestrator.name,
                operation_type="max_loops_warning",
                operation_detail={
                    "max_loops": MAX_ORCHESTRATOR_LOOPS,
                    "final_response_preview": final_response[:200],
                },
            )
            logger.warning(
                f"Orchestrator reached max loops ({MAX_ORCHESTRATOR_LOOPS}) for conversation {conversation_id}"
            )

        return final_response

    # ------------------------------------------------------------------
    # Public API: process_message_stream (streaming)
    # ------------------------------------------------------------------

    async def process_message_stream(
        self,
        conversation_id: str,
        user_content: str,
        channel: str = "web",
    ) -> AsyncGenerator[str, None]:
        """处理消息（流式 SSE）— 使用 LangGraph StateGraph 编排
        
        与原始 AgentRuntime.process_message_stream 行为完全一致：
        - 工具调用阶段使用 ainvoke（非流式）
        - 最终回复使用 astream（流式输出）
        - 流式输出失败时降级为分块输出
        """
        # 1. 查找编排器
        orchestrator = await self._find_orchestrator(channel)
        if not orchestrator:
            yield "系统尚未配置智能体，请联系管理员。"
            return

        self._orchestrator = orchestrator

        # 2. 记录流式调度日志
        dispatch_start = time.time()
        await agent_log_service.write_log(
            conversation_id=conversation_id,
            agent_id=orchestrator.id,
            agent_name=orchestrator.name,
            operation_type="streaming_dispatch",
            operation_detail={"user_content": user_content, "channel": channel},
        )

        # 3. 检查转人工关键词
        should_transfer, reason, detail = self._should_transfer_to_human(orchestrator, user_content)
        if should_transfer:
            await agent_log_service.write_log(
                conversation_id=conversation_id,
                agent_id=orchestrator.id,
                agent_name=orchestrator.name,
                operation_type="human_transfer",
                operation_detail={"reason": reason, "detail": detail, "source": "transfer_keywords"},
            )
            yield "__TRANSFER_TO_HUMAN__"
            return

        # 4. 构建 LLM 实例
        llm = await self._build_llm_instance(orchestrator)
        if not llm:
            yield "系统智能体模型配置异常，请联系管理员。"
            return

        self._llm = llm

        # 5. 构建工具列表
        tools = await self._build_orchestrator_tools(orchestrator)
        self._tools = tools

        # 6. 构建 System Prompt
        context = AgentContext(
            base_prompt=orchestrator.system_prompt
            or "你是一个专业的智能客服编排器。你的职责是理解用户的问题，调用合适的子智能体来处理，或直接回复用户。",
            channel=channel,
        )
        for agent_skill in orchestrator.skills:
            skill = agent_skill.skill
            if skill and skill.is_active():
                desc = skill.description or skill.display_name or skill.name
                context.skill_metadata.append(f"- {skill.name}: {desc}")

        for tool_def in tools:
            func_info = tool_def.get("function", {})
            tool_name = func_info.get("name", "")
            tool_desc = func_info.get("description", "")
            if tool_name:
                readonly_mark = " [只读]" if tool_def.get("is_readonly") else ""
                destructive_mark = " [需谨慎]" if tool_def.get("is_destructive") else ""
                context.tool_descriptions.append(
                    f"- {tool_name}: {tool_desc}{readonly_mark}{destructive_mark}"
                )

        system_prompt = context.build_system_prompt()

        # 7. 构建初始状态并运行 StateGraph（非流式处理工具调用）
        initial_state: OrchestratorState = {
            "messages": [
                SystemMessage(content=system_prompt),
                HumanMessage(content=user_content),
            ],
            "loop_count": 0,
            "should_transfer": False,
            "transfer_reason": "",
            "conversation_id": conversation_id,
        }

        config: RunnableConfig = {"configurable": {"thread_id": conversation_id}}

        try:
            final_state = await self._graph.ainvoke(initial_state, config)
        except Exception as e:
            logger.error(f"Graph execution error: {e}")
            yield "抱歉，系统暂时无法处理您的消息，请稍后再试。"
            return

        # 8. 检查是否转人工
        if final_state.get("should_transfer"):
            yield "__TRANSFER_TO_HUMAN__"
            return

        # 9. 获取最终消息
        messages = final_state.get("messages", [])
        final_content = ""

        # 找到最后一条 AIMessage 的 content
        for msg in reversed(messages):
            if isinstance(msg, AIMessage) and msg.content:
                final_content = msg.content if isinstance(msg.content, str) else str(msg.content)
                break

        if not final_content:
            # 达到最大循环或 LLM 首轮失败
            if final_state.get("loop_count", 0) >= MAX_ORCHESTRATOR_LOOPS:
                await agent_log_service.write_log(
                    conversation_id=conversation_id,
                    agent_id=orchestrator.id,
                    agent_name=orchestrator.name,
                    operation_type="max_loops_warning",
                    operation_detail={"max_loops": MAX_ORCHESTRATOR_LOOPS},
                )
                logger.warning(
                    f"Orchestrator stream reached max loops ({MAX_ORCHESTRATOR_LOOPS}) for conversation {conversation_id}"
                )
            if final_state.get("loop_count", 0) == 0:
                yield "抱歉，系统暂时无法处理您的消息，请稍后再试。"
            else:
                yield "抱歉，我暂时无法给出明确的答复，请稍后再试。"
            return

        # 10. 流式输出最终回复（与原始逻辑一致：使用 astream 重新流式输出）
        try:
            stream_start = time.time()
            if tools:
                llm_with_tools = llm.bind_tools(cast("list[dict[str, Any]]", tools))
                stream = llm_with_tools.astream(messages)
            else:
                stream = llm.astream(messages)
            async for chunk in stream:
                if chunk.content:
                    yield chunk.content if isinstance(chunk.content, str) else str(chunk.content)
            stream_duration_ms = int((time.time() - stream_start) * 1000)
            await agent_log_service.write_log(
                conversation_id=conversation_id,
                agent_id=orchestrator.id,
                agent_name=orchestrator.name,
                operation_type="stream_output",
                operation_detail={"content_length": len(final_content)},
                duration_ms=stream_duration_ms,
            )
        except Exception as e:
            logger.warning(f"Stream output error, falling back to chunked output: {e}")
            # 降级为分块输出（与原始逻辑一致）
            for i in range(0, len(final_content), 2):
                yield final_content[i : i + 2]