"""Plan-work-verify-improve harness for PLE engineering tasks.

One task runs through five phases, each a separate model conversation on a
shared streaming engine:

0. Recon: the harness itself lists the task files and probes the container's
   Python libraries (no model call), so the plan starts grounded.
1. Plan: a read-only planner writes a structured plan — deliverables with
   exact paths, a hard-constraint ledger, soft constraints and any
   optimization objective, method, and how each item will be checked.
2. Work: a worker with full tools executes the plan, writing each deliverable
   early and re-opening it to check it.
3. Verify: a fresh read-only verifier opens every deliverable, recomputes key
   numbers, and marks every hard constraint MET / VIOLATED / UNCHECKED.
   Gaps go back to the worker for up to two fix rounds.
4. Improve: when verification passes, time remains, and the plan named an
   optimization objective, the worker improves the objective (backing the
   deliverables up first), then a short re-verification checks the hard
   constraints again; a failed re-verification restores the backup.
5. Finish: a final summary naming each deliverable, its key results, and the
   hard-constraint compliance statement.

The engine streams Chat Completions with retries, repairs rejected requests
(context overflow, unsupported parameters, output ceilings), continues
length-cut replies, and compacts long conversations (cutting old tool
results, then summarizing). Task MCP servers are offered directly when few,
or through a catalog (`mcp_find` / `mcp_call`) when many. Short tasks
(under 900 s, such as the kit's smoke checks) skip the plan/verify phases.

Environment: MODEL_NAME / MODEL_BASE_URL / MODEL_API_KEY are injected by the
evaluator. Optional: MAX_OUTPUT_TOKENS (32000), COMPACT_AT_TOKENS (150000),
RESULT_CHARS (30000), REASONING_EFFORT (max for Claude/GLM/GPT-6/DeepSeek-V4,
xhigh for Gemini 4 Hydrogen, high otherwise).
"""

from __future__ import annotations

import asyncio
import json
import os
import posixpath
import re
import sys
from typing import Any

import openai
import taskbridge

MODEL = os.environ.get("MODEL_NAME", "")
MAX_EFFORT_MODELS = ("claude", "glm", "gpt-6", "deepseek-v4")
# Gemini 4 Hydrogen's top thinking level is "xhigh" (no "max" tier).
XHIGH_EFFORT_MODELS = ("hydrogen",)
EFFORT = os.environ.get("REASONING_EFFORT") or (
    "max" if any(m in MODEL.lower() for m in MAX_EFFORT_MODELS)
    else "xhigh" if any(m in MODEL.lower() for m in XHIGH_EFFORT_MODELS)
    else "high"
)
# Claude reuses a cached prompt prefix only where a request marks one.
CACHE_MARK = "claude" in MODEL.lower()
COMPACT_AT_TOKENS = int(os.environ.get("COMPACT_AT_TOKENS", "150000"))
RESULT_CHARS = int(os.environ.get("RESULT_CHARS", "30000"))
TRACKED_RESULT_CHARS = 200_000
DIRECT_MCP_CHARS = 40_000  # MCP tools offered directly up to this much JSON
MAX_TOOLS = 128  # functions one request may offer, built-ins included
KEEP_RECENT_RESULTS = 12
FINISH_MARGIN_SEC = 180
SHORT_TASK_SEC = 900  # below this, run the worker alone
RETRY_WAITS = (5, 15, 30, 60, 120)
MIN_OUTPUT = 1024
UNREAD_KEEP = 600
CONTEXT_MARGIN = 1024
MAX_FIX_ROUNDS = 2
MAX_NUDGES = 3

# How endpoints word an error saying the conversation no longer fits, the
# window/prompt sizes in such an error, and a refusal of a parameter outright.
CONTEXT_FULL = re.compile(
    r"context.?(length|window|size|limit)|maximum context|too many"
    r" tokens|prompt is too long|maximum prompt length"
    r"|(input|prompt|request|messages?)\b[^.]{0,40}(too long|exceed)"
    r"|exceed[^.]{0,40}(token|context)",
    re.I,
)
WINDOW_RE = re.compile(
    r"maximum context length (?:is |of )?(\d+)"
    r"|context (?:window|length|size)(?: limit)?(?: is| of)? (\d+)"
    r"|tokens? > (\d+) maximum|maximum number of tokens allowed \((\d+)\)"
    r"|maximum prompt length is (\d+)",
    re.I,
)
PROMPT_RE = re.compile(
    r"(\d+) input tokens|(\d+) in the messages|prompt is too long: (\d+)"
    r"|input token count \((\d+)\)|request contains (\d+) tokens",
    re.I,
)
UNSUPPORTED = re.compile(
    r"unsupported|unrecogni[sz]ed|unknown|not supported|does not support|not"
    r" (allowed|permitted)"
    r"|extra (inputs|fields)|unexpected",
    re.I,
)
# Streamed fields beyond these are provider extras (Gemini thought
# signatures, Claude thinking blocks) and must go back with the message.
CALL_FIELDS = {"index", "id", "type", "function"}
FUNCTION_FIELDS = {"name", "arguments"}
DELTA_FIELDS = {
    "role",
    "content",
    "tool_calls",
    "function_call",
    "refusal",
    "audio",
    "annotations",
    "reasoning_content",
    "reasoning",
}

client = openai.AsyncOpenAI(
    base_url=os.environ.get("MODEL_BASE_URL"),
    # "unset" keeps the server listening even if the key env is absent;
    # the evaluator always injects MODEL_API_KEY for real runs.
    api_key=os.environ.get("MODEL_API_KEY") or "unset",
    max_retries=0,
    timeout=1800,
)

RECON = r"""
echo '== files (size path) =='
find . -maxdepth 4 -type f -printf '%s %p\n' 2>/dev/null | sort -k2 | head -200
echo '== dirs =='
find . -maxdepth 3 -type d 2>/dev/null | head -60
echo '== python =='
python3 --version 2>&1
python3 -c "
import importlib.util as u
mods = ['numpy','pandas','scipy','matplotlib','openpyxl','docx','pptx','reportlab','fitz','PIL','sklearn','sympy','ezdxf','trimesh','ifcopenshell','openpyxl','xlrd']
print(' '.join(m + ('=ok' if u.find_spec(m) else '=no') for m in dict.fromkeys(mods)))
" 2>&1
echo '== tools =='
for t in git gcc g++ make node libreoffice pdftotext unzip zip jq; do command -v $t >/dev/null 2>&1 && echo "$t ok" || echo "$t no"; done
echo '== disk =='
df -h . 2>/dev/null | tail -1
"""

PLANNER = """You plan an engineering task that another engineer will carry out in a Linux container with no internet \
access. Your tools act inside it (bash starts in {workdir}); inspect the task's files, but do not create or change \
any file. A short automated reconnaissance of the container follows the task.

Reply with the plan in exactly this structure:

## Deliverables
Each deliverable the task requires: its exact path, its format, and what it must contain. Use the paths and formats \
the task states; where the task leaves a choice, pick a format graders extract directly (md, txt, csv, json, xlsx, \
docx, pdf) and a clear path under {workdir}.

## Hard constraints
Every safety or feasibility constraint whose violation would make the work unacceptable (code limits, capacities, \
clearances, required inclusions, format rules). Number them H1, H2, ... and note where each comes from.

## Soft constraints
Preferences and secondary requirements, numbered S1, S2, ...

## Objective
If the task asks to optimize something (minimize cost, maximize capacity, ...), state the objective precisely and \
what a merely compliant baseline would score. Otherwise write exactly: none — compliance task.

## Method
The data, formulas or code provisions, and computation steps, in order. Name the input files each step reads.

## Verification
For each deliverable and each hard constraint, how the result will be checked (recompute, open and inspect, run a \
test), concretely enough to execute."""

WORKER = """You are an expert engineer working on a task in a Linux container with no internet access. Your tools \
act inside it, and bash starts in {workdir}. The task, a container reconnaissance, and a plan follow. Use the plan, \
and correct it where the files show it is wrong.

How to work:
- Act through the tool-calling interface only. Never write a tool call as text or JSON in your reply; \
describing an action does not perform it.
- Write each deliverable to its planned path early (a complete first version), then improve it. A file that exists \
is graded even if you run out of time.
- Compute numbers with code, not by hand; check units and orders of magnitude. Save calculation scripts next to the \
deliverables (they are not graded, but they let you re-run checks).
- Produce office and binary formats (docx, xlsx, pdf, zip, ...) with code so they are real files of that format. \
After writing each deliverable, open it again and check it: readable, complete, every part the task asks for.
- Keep a file notes.md in {workdir}: progress, key numbers, decisions, what remains. Update it as you go.
- Satisfy every hard constraint in the plan before optimizing anything. When the task says how the result is \
checked, check it that way yourself.
- When a tool returns a value the task asks you to record or use, write the value itself verbatim — never the \
tool's name, a field name, or a placeholder.
- If a tool call fails, fix the cause and retry. Never write an error message or a placeholder into a deliverable; \
a deliverable holds results, not diagnostics. In particular, output like "No such file or directory" from a \
command you ran is never content: if you meant to write a value from an earlier tool result, write that value.
- You have about {minutes} minutes in total; the time left is shown after your tool results.{mcp}

When the work is done, answer without calling a tool: each deliverable's path, its key results, and a statement that \
each hard constraint is met (or which one is not, and why)."""

VERIFIER = """You check an engineer's work on a task in a Linux container. You get the task, the plan, and the \
engineer's summary. Your tools act inside the container (bash starts in {workdir}); open every deliverable and check \
it against the task and the plan. Do not create or change any file.

Check, in order:
1. Each deliverable exists at its planned path, is a real file of the stated format, and contains every part the \
task asks for.
2. The key numbers: recompute them independently from the input files (run your own short calculations; do not \
trust the summary). When a deliverable must hold a value returned by a tool, call that tool yourself and \
compare exactly — a plausible-looking value is not enough.
3. Every hard constraint H1, H2, ... from the plan: mark each MET, VIOLATED, or UNCHECKED, with the evidence \
(the value you computed or saw, and the limit).
4. The objective, if the plan named one: state the achieved value.

If every deliverable is complete and every hard constraint is MET, reply with the single word PASS and nothing \
else. Otherwise reply with a numbered list of the gaps, each specific enough to fix (path, expected, found)."""

IMPROVER = """The deliverables below passed verification. Time remains, and the task rewards a better objective. \
Improve the objective stated in the plan without breaking any hard constraint.

Rules:
- First copy every deliverable to a backup (same path with .bak appended) so the verified version can be restored.
- Then improve: search for a better design (cheaper, lighter, higher capacity, ...) with code, checking every hard \
constraint after each candidate change. Keep a candidate only if all hard constraints still hold and the objective \
actually improves; otherwise revert that change.
- Rewrite the deliverables with the improved design, re-open them to check, and update notes.md.
- Answer without calling a tool: the objective before and after, what changed, and the hard-constraint check results. \
If you could not improve, say so and confirm the verified deliverables are unchanged."""

SHORT_VERIFIER = """You check an engineer's work on a short task in a Linux container. You get the task and the \
engineer's summary. Your tools act inside the container (bash starts in {workdir}); open the file(s) the task \
asks for and compare their actual content with what the task requires. When the task says a file must hold a \
value returned by a tool, call that tool yourself and compare the file's content with the returned value \
exactly — a plausible-looking value is not enough, and the engineer's summary is not evidence. Do not create \
or change any file.

If every required file exists and its content is exactly what the task asks for (not an error message, not a \
placeholder, not a field name instead of a value), reply with the single word PASS and nothing else. Otherwise \
reply with a numbered list of the gaps: the path, what the task asks for, and what you found."""

SUMMARY_PROMPT = """The conversation is getting long, so the earlier turns will be removed. Write notes that let \
you continue without them: what the task requires, the plan's deliverables and hard constraints, what you found in \
the files, every file you created or changed (path and state), the key numbers and decisions so far, and what \
remains to do. Be specific."""

MCP_DIRECT = """

The task also offers its own tools (the functions named <server>__<tool>). Use them where they fit (documents, \
spreadsheets, email, CAD applications)."""

MCP_CATALOG = """

The task also offers its own tools, listed below by server. Call mcp_find to see a tool's parameters, then mcp_call \
to run it.
{catalog}"""


def tool(name: str, description: str, required: list[str], **properties: Any) -> dict[str, Any]:
  """Builds an OpenAI function-tool definition dictionary."""
  return {
      "type": "function",
      "function": {
          "name": name,
          "description": description,
          "parameters": {
              "type": "object",
              "properties": properties,
              "required": required,
          },
      },
  }


TOOLS = [
    tool(
        "bash",
        "Run a bash command in the task container and return its exit code and"
        " output. Each call starts a new shell in the working directory: only"
        " files persist between calls.",
        ["command"],
        command={"type": "string"},
        timeout_sec={
            "type": "integer",
            "description": "Stop the command after this many seconds (default 120).",
        },
    ),
    tool(
        "read_file",
        "Read a text file from the task container.",
        ["path"],
        path={"type": "string"},
    ),
    tool(
        "write_file",
        "Create or overwrite a file in the task container; parent directories"
        " are created.",
        ["path", "content"],
        path={"type": "string"},
        content={"type": "string"},
        append={
            "type": "boolean",
            "description": "Add to the end of the file instead (write a large file in parts).",
        },
    ),
    tool(
        "edit_file",
        "Replace exact text in a file. old_text must occur exactly once unless"
        " replace_all is true.",
        ["path", "old_text", "new_text"],
        path={"type": "string"},
        old_text={"type": "string"},
        new_text={"type": "string"},
        replace_all={"type": "boolean"},
    ),
]
READ_ONLY = TOOLS[:2]
MCP_TOOLS = [
    tool(
        "mcp_find",
        "Show the description and parameters of the task's own tools that match"
        " a query.",
        ["query"],
        query={
            "type": "string",
            "description": "A tool name, or words describing what you need.",
        },
    ),
    tool(
        "mcp_call",
        "Run one of the task's own tools.",
        ["tool", "arguments"],
        tool={"type": "string", "description": "The tool's name as listed."},
        arguments={"type": "object"},
    ),
]


def clip(text: str, limit: int = RESULT_CHARS) -> str:
  """Truncates `text` in the middle if it exceeds `limit` characters."""
  if len(text) <= limit:
    return text
  head = limit * 2 // 3
  return (
      f"{text[:head]}\n[... {len(text) - limit} characters cut"
      f" ...]\n{text[-(limit - head):]}"
  )


def parse_arguments(call: dict[str, Any]) -> dict[str, Any] | str:
  """Parses a tool call's arguments into a dict or returns an error string.

  Rewrites `call["arguments"]` as canonical JSON ("{}" when invalid) because
  endpoints reject conversations containing malformed tool-call arguments.
  A light repair (stripping code fences) is attempted before giving up.
  """

  def reject(constant):
    raise ValueError(f"{constant} is not valid JSON")

  raw = (call["arguments"] or "{}").strip()
  if raw.startswith("```"):
    raw = re.sub(r"^```[a-zA-Z]*\n?|\n?```$", "", raw).strip()
  try:
    args = json.loads(raw, parse_constant=reject)
    if not isinstance(args, dict):
      raise ValueError("the arguments must be a JSON object")
    call["arguments"] = (
        json.dumps(args, ensure_ascii=False)
        .encode("utf-8", "replace")
        .decode("utf-8")
    )
    return args
  except ValueError as exc:
    call["arguments"] = "{}"
    return (
        f"error: the arguments are not a valid JSON object ({exc}); send the"
        " call again"
    )


def unique_name(name: str, taken: Any) -> str:
  """Truncates `name` to 64 chars and appends `_2`, `_3`, ... if in `taken`."""
  candidate, n = name[:64], 1
  while candidate in taken:
    n += 1
    candidate = f"{name[:63 - len(str(n))]}_{n}"
  return candidate


def visible(text: str) -> str:
  """Strips `<think>...</think>` reasoning blocks from `text`."""
  return re.sub(r"<think>.*?(</think>|$)", "", text or "", flags=re.S).strip()


def extra_fields(part: Any, known: set[str]) -> dict[str, Any]:
  """Extracts non-null provider extra fields from a streamed SDK object."""
  fields = getattr(part, "model_extra", None) or {}
  return {k: v for k, v in fields.items() if k not in known and v is not None}


def merged(old: Any, new: Any, key: str = "") -> Any:
  """Merges a streamed delta's extra field value `new` into `old`."""
  if key == "thinking_blocks" and isinstance(new, list):
    return thinking_blocks(old if isinstance(old, list) else [], new)
  if isinstance(old, dict) and isinstance(new, dict):
    return {**old, **{k: merged(old.get(k), v, k) for k, v in new.items()}}
  if isinstance(old, list) and isinstance(new, list):
    return old + new
  return new


def thinking_blocks(blocks: list[dict[str, Any]], new: list[Any]) -> list[dict[str, Any]]:
  """Accumulates streamed Claude `thinking_blocks` deltas."""
  out = [dict(b) for b in blocks]
  for b in new:
    if not isinstance(b, dict):
      continue
    last = out[-1] if out else None
    if (
        last is None
        or last.get("signature")
        or last.get("data")
        or b.get("data")
        or last.get("type") != b.get("type")
    ):
      out.append(dict(b))
      continue
    last["thinking"] = (last.get("thinking") or "") + (b.get("thinking") or "")
    if b.get("signature"):
      last["signature"] = b["signature"]
  return out


def signed(block: Any) -> bool:
  """Returns whether `block` has a `signature` or redacted `data` field."""
  return isinstance(block, dict) and bool(
      block.get("signature") or block.get("data")
  )


def drop_thinking(message: dict[str, Any]) -> dict[str, Any]:
  """Drops unsigned Claude thinking blocks, which Claude would reject."""
  if isinstance(message.get("thinking_blocks"), list):
    message["thinking_blocks"] = [
        b for b in message["thinking_blocks"] if signed(b)
    ]
  fields = message.get("provider_specific_fields")
  if isinstance(fields, dict) and isinstance(fields.get("thinking_blocks"), list):
    message["provider_specific_fields"] = {
        **fields,
        "thinking_blocks": [b for b in fields["thinking_blocks"] if signed(b)],
    }
  return message


def marked(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """Returns the messages a call sends, with Claude cache marks when needed.

  Only messages with non-empty string content can carry a mark (the mark
  rides on a text block); the system message and the latest such message
  are marked. A message-level ``cache_control`` key would be an unknown
  field for strict endpoints, so unmarkable messages are left alone.
  """
  if not CACHE_MARK:
    return messages
  out = list(messages)
  markable = [
      i
      for i, m in enumerate(out)
      if isinstance(m.get("content"), str) and m["content"]
  ]
  for i in {markable[0], markable[-1]} if markable else ():
    out[i] = {
        **out[i],
        "content": [{
            "type": "text",
            "text": out[i]["content"],
            "cache_control": {"type": "ephemeral"},
        }],
    }
  return out


class MCPServer(taskbridge.MCPClient):
  """Client wrapper for one task MCP server and its discovered tools."""

  def __init__(self, session: taskbridge.Session, spec: dict[str, Any]):
    super().__init__(session, spec["url"], client="xiaozhi-ple-harness")
    self.name = spec["name"]
    self.tools: list[dict[str, Any]] = []

  async def start(self) -> None:
    """Initializes the MCP session and fetches the server's tool list."""
    await self.initialize()
    self.tools = await self.list_tools()

  async def call(self, name: str, arguments: dict[str, Any]) -> str:
    """Calls tool `name` and formats the result as text."""
    result = await self.call_tool(name, arguments)
    parts = []
    content = (
        result.get("content") if isinstance(result.get("content"), list) else []
    )
    for item in content:
      kind = item.get("type") if isinstance(item, dict) else None
      if kind == "text":
        parts.append(str(item.get("text", "")))
      elif kind == "resource":
        parts.append(json.dumps(item.get("resource"))[:RESULT_CHARS])
      elif kind == "resource_link":
        parts.append(json.dumps(item)[:RESULT_CHARS])
      else:
        parts.append(f"[{kind or 'unknown'} content not shown]")
    if not parts and result.get("structuredContent") is not None:
      structured = result["structuredContent"]
      if isinstance(structured, dict):
        # Render "field = value" lines: models otherwise sometimes copy a
        # field name into a deliverable instead of the value it holds.
        parts.append(
            "\n".join(
                f"{k} = {json.dumps(v, ensure_ascii=False)}"
                for k, v in structured.items()
            )
            or "{}"
        )
      else:
        parts.append(json.dumps(structured, ensure_ascii=False))
    text = "\n".join(parts) or "(no content)"
    return f"error: {text}" if result.get("isError") else text


class Reply:
  """Accumulates a streamed chat-completion response and its tool calls."""

  def __init__(self):
    self.text, self.reasoning, self.calls, self.usage, self.finish = (
        "",
        "",
        {},
        None,
        None,
    )
    self.extra = {}
    self._by_index, self._by_id, self._last = {}, {}, None

  def add_call(self, part: Any) -> None:
    """Adds one streamed tool-call delta to the accumulated calls."""
    index, call_id = (
        getattr(part, "index", None),
        getattr(part, "id", None) or "",
    )
    function = getattr(part, "function", None)
    name = (getattr(function, "name", None) or "") if function else ""
    key = self._by_index.get(index) if index is not None else None
    if (
        key is not None
        and call_id
        and self.calls[key]["id"] not in ("", call_id)
    ):
      key = None
    if (
        key is not None
        and not call_id
        and name
        and self._another_call(self.calls[key], name)
    ):
      key = None
    if key is None and call_id:
      key = self._by_id.get(call_id)
    if (
        key is None
        and index is None
        and not call_id
        and self._last is not None
        and not (name and self._another_call(self.calls[self._last], name))
    ):
      key = self._last
    if key is None:
      key = len(self.calls)
      self.calls[key] = {
          "id": "",
          "name": "",
          "arguments": "",
          "extra": {},
          "function_extra": {},
      }
    if index is not None:
      self._by_index[index] = key
    if call_id:
      self._by_id[call_id] = key
    call = self.calls[key]
    call["id"] = call["id"] or call_id
    call["name"] = call["name"] or name
    call["arguments"] += (
        (getattr(function, "arguments", None) or "") if function else ""
    )
    call["extra"] = merged(call["extra"], extra_fields(part, CALL_FIELDS))
    if function:
      call["function_extra"] = merged(
          call["function_extra"], extra_fields(function, FUNCTION_FIELDS)
      )
    self._last = key

  @staticmethod
  def _another_call(call: dict[str, Any], name: str) -> bool:
    """Checks whether a delta for `name` starts a new tool call."""
    if not call["name"]:
      return False
    if name != call["name"]:
      return True
    try:
      return isinstance(json.loads(call["arguments"]), dict)
    except ValueError:
      return False

  def message(self) -> dict[str, Any]:
    """Builds the assistant message dict for the conversation history."""
    message = {**self.extra, "role": "assistant", "content": self.text or None}
    if self.calls:
      message["tool_calls"] = [
          {
              **c["extra"],
              "id": c["id"],
              "type": "function",
              "function": {
                  **c["function_extra"],
                  "name": c["name"],
                  "arguments": c["arguments"],
              },
          }
          for c in self.calls.values()
      ]
    if self.reasoning:
      message["reasoning_content"] = self.reasoning
    return drop_thinking(message)


class OutOfTime(Exception):
  """Raised when retrying a failed model call would exceed the time budget."""


class CutOff(asyncio.TimeoutError):
  """Raised when a streamed reply is cut off by its per-call deadline."""


class StreamBadRequest(openai.OpenAIError):
  """An in-stream error that marks a bad request (400-equivalent)."""


BAD_REQUEST = frozenset({
    "invalid_request_error",
    "context_length_exceeded",
    "invalid_value",
    "invalid_prompt",
})


def stream_error(error: Any) -> openai.OpenAIError:
  """Classifies an in-stream error object as bad request or truncated stream."""

  def field(name: str) -> Any:
    if isinstance(error, dict):
      return error.get(name)
    return getattr(error, name, None)

  message = str(field("message") or "")
  named = {field("type"), field("code")} & BAD_REQUEST
  if named or CONTEXT_FULL.search(message):
    return StreamBadRequest(message)
  return StreamCut(f"the stream reported an error: {message}")


class StreamCut(openai.OpenAIError):
  """Raised when a stream ends before reporting a finish reason."""


class Engine:
  """Model-call machinery shared by every phase conversation.

  Holds the adaptive request state (output ceiling, token-parameter name,
  reasoning effort, learned context window) and the task's MCP registry.
  Each phase runs `converse` on its own message list.
  """

  def __init__(self, session: taskbridge.Session):
    self.session = session
    self.mcp: dict[str, tuple[MCPServer, dict[str, Any]]] = {}
    self.mcp_tools: list[dict[str, Any]] = []
    self.mcp_note = ""
    self.last_result = ""
    self.last_mcp_result = ""
    self.mcp_results: dict[str, str] = {}
    self.output_ceiling = int(os.environ.get("MAX_OUTPUT_TOKENS", "32000"))
    self.context_window: int | None = None
    self.max_output = self.output_ceiling
    # max_tokens is honored by OpenAI-compatible servers (Ollama, vLLM)
    # that may silently ignore max_completion_tokens and leave replies
    # unbounded; hosted APIs that reject max_tokens are switched by
    # the use_max_completion_tokens remedy below.
    self.token_limit = "max_tokens"
    self.effort = {"reasoning_effort": EFFORT}
    self.stream_options: dict[str, Any] = {"include_usage": True}
    self.prompt_tokens = 0
    total = session.time_left()
    self.finish_margin = (
        FINISH_MARGIN_SEC
        if total is None
        else max(20.0, min(float(FINISH_MARGIN_SEC), total / 50))
    )

  # ---- MCP wiring -------------------------------------------------------

  async def connect_mcp(self) -> None:
    """Connects to the task's MCP servers and registers their tools."""
    for spec in self.session.mcp_servers:
      server = MCPServer(self.session, spec)
      try:
        await server.start()
      except (taskbridge.TaskError, RuntimeError, ValueError) as exc:
        await self.session.log(f"MCP server {server.name} unavailable: {exc}")
        continue
      for t in server.tools:
        name = re.sub(r"[^A-Za-z0-9_-]", "_", f"{server.name}__{t['name']}")
        self.mcp[unique_name(name, self.mcp)] = (server, t)
      await self.session.log(
          f"MCP server {server.name}: {len(server.tools)} tools"
      )
    if not self.mcp:
      return
    functions = [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": (t.get("description") or t["name"])[:1024],
                "parameters": (
                    {
                        k: v
                        for k, v in (t.get("inputSchema") or {}).items()
                        if k != "$schema"
                    }
                    or {"type": "object", "properties": {}}
                ),
            },
        }
        for name, (_, t) in self.mcp.items()
    ]
    if (
        len(json.dumps(functions)) <= DIRECT_MCP_CHARS
        and len(TOOLS) + len(functions) <= MAX_TOOLS
    ):
      self.mcp_tools = functions
      self.mcp_note = MCP_DIRECT
      return
    self.mcp_tools = list(MCP_TOOLS)
    servers: dict[str, list[str]] = {}
    for name, (server, _) in self.mcp.items():
      servers.setdefault(server.name, []).append(name)
    self.mcp_note = MCP_CATALOG.format(
        catalog="\n".join(
            f"{s}: {', '.join(names)}" for s, names in servers.items()
        )
    )

  def find_mcp(self, query: str) -> str:
    """Finds MCP tools matching `query` and formats their schemas."""
    words = [w for w in re.split(r"[^a-z0-9]+", query.lower()) if w]

    def score(item):
      name, (_, t) = item
      text = f"{name} {t.get('description') or ''}".lower()
      return (
          (query == name) * 100
          + sum(w in name.lower() for w in words) * 3
          + sum(w in text for w in words)
      )

    best = [
        item
        for item in sorted(self.mcp.items(), key=score, reverse=True)[:8]
        if score(item) > 0
    ]
    if not best:
      return (
          f"no tool matches {query!r}; the names are listed in the system"
          " prompt"
      )
    found = [
        f"{name}: {(t.get('description') or '')[:400]}\nparameters:"
        f" {json.dumps(t.get('inputSchema') or {})}"
        for name, (_, t) in best
    ]
    while len(found) > 1 and len("\n\n".join(found)) > RESULT_CHARS:
      found.pop()
    return "\n\n".join(found)

  # ---- conversation loop -------------------------------------------------

  async def converse(
      self,
      messages: list[dict[str, Any]],
      tools: list[dict[str, Any]],
      until: float,
      final: bool = False,
      label: str = "",
  ) -> str:
    """Runs the tool-calling loop on `messages` until the model answers.

    `until` is the seconds-left threshold at which this phase wraps up.
    With `final`, every text reply updates `session.final_message`.
    Returns the phase's final text.
    """
    nudges, head = 0, ""
    while True:
      left = self.session.time_left()
      if left is not None and left < until:
        return await self.wrap_up(messages, label)
      try:
        reply = await self.complete(messages, tools, reserve=until, head=head)
      except (OutOfTime, CutOff):
        return await self.wrap_up(messages, label)
      arguments = [parse_arguments(call) for call in reply.calls.values()]
      if reply.text or reply.calls:
        messages.append(reply.message())
      text = visible(head + reply.text)
      if final and text:
        self.session.final_message = text
      if not reply.calls:
        if visible(reply.text) and reply.finish == "length":
          nudges, head = 0, head + reply.text
          messages.append({
              "role": "user",
              "content": (
                  f"Your reply was cut off at the {self.max_output}-token"
                  " output limit. Continue where it stopped, and put long"
                  " content in files with write_file rather than in a reply."
              ),
          })
          continue
        if visible(reply.text) or nudges >= MAX_NUDGES:
          return text
        nudges += 1
        messages.append({
            "role": "user",
            "content": (
                "Continue the task; when it is done, answer with your"
                " summary."
            ),
        })
        continue
      nudges, head = 0, ""
      for call, args in zip(reply.calls.values(), arguments):
        result = (
            await self.run_tool(call["name"], args)
            if isinstance(args, dict)
            else args
        )
        if reply.finish == "length" and isinstance(args, str):
          result += (
              f" Your reply hit the {self.max_output}-token output limit;"
              " write large files in parts."
          )
        messages.append(
            {"role": "tool", "tool_call_id": call["id"], "content": result}
        )
      left = self.session.time_left()
      if left is not None:
        messages[-1]["content"] += f"\n[{int(left // 60)} minutes left]"
      if self.prompt_tokens > self.compact_at():
        await self.compact(messages)

  async def wrap_up(self, messages: list[dict[str, Any]], label: str) -> str:
    """Asks for a final answer without tools when a phase's time is up."""
    messages.append({
        "role": "user",
        "content": (
            "Time is almost up for this step. Stop working now and answer"
            " with your final summary for this step."
        ),
    })
    left = self.session.time_left()
    reserve = (
        0 if left is None else left - max(5, taskbridge.time_share(left, 30))
    )
    try:
      reply = await self.complete(
          messages, [], tool_choice="none", reserve=reserve, head=""
      )
      return visible(reply.text)
    except (CutOff, openai.OpenAIError, OutOfTime):
      return ""

  # ---- model calls --------------------------------------------------------

  async def complete(
      self,
      messages: list[dict[str, Any]],
      tools: list[dict[str, Any]],
      tool_choice: str = "auto",
      reserve: float | None = None,
      head: str | None = None,
  ) -> Reply:
    """Streams one completion with retries and context-limit recovery."""
    reserve = self.finish_margin if reserve is None else reserve
    waits = iter(RETRY_WAITS)
    while True:
      try:
        reply = await self.stream(messages, tools, tool_choice, reserve, head)
        if reply.finish is None:
          raise StreamCut("the stream ended without a finish reason")
        await self.record(reply, messages)
        return reply
      except openai.APIStatusError as exc:
        if exc.status_code == 400 and await self.remedy(str(exc), messages):
          continue
        if not (exc.status_code in (408, 409, 429) or exc.status_code >= 500):
          raise
        failure = exc
      except StreamBadRequest as exc:
        if await self.remedy(str(exc), messages):
          continue
        raise
      except (openai.APIError, StreamCut) as exc:
        failure = exc
      wait = next(waits, None)
      if wait is None:
        raise failure
      left = self.session.time_left()
      if left is not None and left - wait < reserve:
        await self.session.log(
            f"model call failed ({str(failure)[:300]}); no time left to"
            f" wait {wait}s"
        )
        raise OutOfTime(str(failure)[:300]) from failure
      await self.session.log(
          f"model call failed ({str(failure)[:300]}); again in {wait}s"
      )
      await asyncio.sleep(wait)

  async def stream(
      self,
      messages: list[dict[str, Any]],
      tools: list[dict[str, Any]],
      tool_choice: str,
      reserve: float,
      head: str | None = None,
  ) -> Reply:
    """Streams a single chat completion up to `reserve` seconds before end."""
    left = self.session.time_left()
    self.max_output = self.output_limit()
    reply = Reply()

    async def read():
      kwargs: dict[str, Any] = {}
      if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = tool_choice
      if self.stream_options:
        kwargs["stream_options"] = self.stream_options
      stream = await client.chat.completions.create(
          model=MODEL,
          messages=marked(messages),
          stream=True,
          **kwargs,
          **self.effort,
          **{self.token_limit: self.max_output},
      )
      async for chunk in stream:
        reply.usage = chunk.usage or reply.usage
        if not chunk.choices:
          continue
        delta = chunk.choices[0].delta
        reply.finish = chunk.choices[0].finish_reason or reply.finish
        reply.text += delta.content or ""
        reply.reasoning += (
            getattr(delta, "reasoning_content", None)
            or getattr(delta, "reasoning", None)
            or ""
        )
        reply.extra = merged(reply.extra, extra_fields(delta, DELTA_FIELDS))
        for part in delta.tool_calls or []:
          reply.add_call(part)

    try:
      await asyncio.wait_for(read(), None if left is None else left - reserve)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
      if head is not None:
        self.session.final_message = (
            visible(head + reply.text) or self.session.final_message
        )
      if isinstance(exc, asyncio.CancelledError):
        raise
      raise CutOff() from None
    except openai.APIError as exc:
      said = {
          "message": getattr(exc, "message", None) or str(exc),
          "type": getattr(exc, "type", None),
          "code": getattr(exc, "code", None),
      }
      if isinstance(exc, openai.APIStatusError) or isinstance(
          stream_error(said), StreamCut
      ):
        raise
      raise StreamBadRequest(said["message"]) from exc
    for n, call in reply.calls.items():
      call["id"] = call["id"] or f"call_{n}_{len(messages)}"
      call["name"] = call["name"].split("<|")[0].strip()
    return reply

  async def record(self, reply: Reply, messages: list[dict[str, Any]]) -> None:
    """Updates `prompt_tokens` from `reply` and reports token usage."""
    if reply.usage is None:
      self.prompt_tokens = self.estimate_prompt_tokens(messages)
      return
    self.prompt_tokens = reply.usage.prompt_tokens or 0
    cached = (
        getattr(
            getattr(reply.usage, "prompt_tokens_details", None),
            "cached_tokens",
            0,
        )
        or 0
    )
    await self.session.usage(
        MODEL,
        reply.usage.prompt_tokens or 0,
        reply.usage.completion_tokens or 0,
        cached,
    )

  # ---- 400 remedies --------------------------------------------------------

  async def remedy(self, error: str, messages: list[dict[str, Any]]) -> bool:
    """Adjusts request parameters for the next call after a bad request."""
    if CONTEXT_FULL.search(error):
      sent, measured = self.max_output, self.learn_context(error)
      if (
          measured
          and self.room() is not None
          and self.room() >= MIN_OUTPUT
          and self.output_limit() < sent
      ):
        return True
      return bool(
          await self.compact(messages, force=True)
          or (not measured and self.output_limit() < sent)
          or self.cut_unread(messages)
      )
    return (
        self.use_max_tokens(error)
        or self.drop_effort(error)
        or self.drop_stream_options(error)
        or self.shrink_output(error)
    )

  def use_max_tokens(self, error: str) -> bool:
    """Switches the token-limit field if `error` rejects the current one."""
    if not UNSUPPORTED.search(error):
      return False
    if self.token_limit == "max_completion_tokens" and (
        "max_completion_tokens" in error
    ):
      self.token_limit = "max_tokens"
      return True
    if self.token_limit == "max_tokens" and "max_tokens" in error:
      self.token_limit = "max_completion_tokens"
      return True
    return False

  def drop_effort(self, error: str) -> bool:
    """Stops sending `reasoning_effort` once an endpoint refuses it."""
    if not self.effort:
      return False
    named = re.search(r"reasoning[._]effort|thinking", error) or (
        "effort" in error.lower() and UNSUPPORTED.search(error)
    )
    if not named:
      return False
    self.effort = {}
    return True

  def drop_stream_options(self, error: str) -> bool:
    """Stops sending `stream_options` once an endpoint refuses it."""
    if not self.stream_options:
      return False
    if not re.search(r"stream_options|include_usage", error):
      return False
    if not UNSUPPORTED.search(error):
      return False
    self.stream_options = {}
    return True

  def shrink_output(self, error: str) -> bool:
    """Lowers `output_ceiling` when `error` indicates a smaller limit."""
    if UNSUPPORTED.search(error):
      return False
    limit = re.search(r"(\d+)\s*\(exclusive\)", error)
    stated = re.search(
        r"at most (\d+)|(\d+), which is the maximum|maximum (?:allowed"
        r" )?(?:number of )?(?:output|"
        r"completion) tokens (?:is |of )?(\d+)",
        error,
        re.I,
    )
    if limit:
      new = int(limit.group(1)) - 1
    elif stated:
      new = int(next(g for g in stated.groups() if g))
    elif re.search(
        r"max_?(completion_)?tokens|maxOutputTokens|output tokens", error, re.I
    ):
      new = self.max_output // 2
    else:
      return False
    if new >= self.max_output or new < MIN_OUTPUT:
      return False
    self.output_ceiling = new
    return True

  def learn_context(self, error: str) -> bool:
    """Extracts context window and prompt token counts from `error`."""
    window, prompt = WINDOW_RE.search(error), PROMPT_RE.search(error)
    if window:
      self.context_window = int(next(g for g in window.groups() if g))
    if prompt:
      self.prompt_tokens = int(next(g for g in prompt.groups() if g))
    return bool(prompt and self.context_window)

  def room(self) -> int | None:
    """Returns remaining output token capacity in the known window."""
    return (
        self.context_window - self.prompt_tokens - CONTEXT_MARGIN
        if self.context_window
        else None
    )

  def output_limit(self) -> int:
    """Computes the max output tokens to request on the next call."""
    room = self.room()
    return (
        self.output_ceiling
        if room is None
        else max(MIN_OUTPUT, min(self.output_ceiling, room))
    )

  def compact_at(self) -> int:
    """Returns the prompt token threshold at which to compact."""
    if not self.context_window:
      return COMPACT_AT_TOKENS
    room = min(self.output_ceiling, self.context_window // 2)
    return max(
        self.context_window // 4,
        min(COMPACT_AT_TOKENS, self.context_window - room - CONTEXT_MARGIN),
    )

  def estimate_prompt_tokens(self, messages: list[dict[str, Any]]) -> int:
    """Estimates prompt token count at four JSON characters per token."""
    return sum(len(json.dumps(m)) for m in messages) // 4

  # ---- compaction ------------------------------------------------------------

  def unread(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Returns tool results appended after the last assistant turn."""
    last = max(
        (n for n, m in enumerate(messages) if m["role"] == "assistant"),
        default=0,
    )
    return [m for m in messages[last:] if m["role"] == "tool"]

  async def compact(
      self, messages: list[dict[str, Any]], force: bool = False
  ) -> bool:
    """Compacts `messages` in place; returns whether anything shrank.

    First truncates older read tool outputs (keeping recent ones unless
    forced). If that is not enough, summarizes older turns into notes.
    Unread tool results are never touched here.
    """
    unread = {id(m) for m in self.unread(messages)}
    results = [
        (n, m) for n, m in enumerate(messages) if m["role"] == "tool"
    ]
    cuts, size = [], max(
        self.estimate_prompt_tokens(messages),
        self.prompt_tokens if force else 0,
    )
    for n, m in results if force else results[:-KEEP_RECENT_RESULTS]:
      if force and self.context_window and size <= self.compact_at():
        break
      if len(m["content"]) > 600 and id(m) not in unread:
        size -= (len(m["content"]) - 400) // 4
        m["content"] = (
            m["content"][:400]
            + "\n[... removed to save context; run the tool again if needed"
            " ...]"
        )
        cuts.append(n)
    if cuts:
      await self.session.log(f"context: cut {len(cuts)} old tool results")
      self.prompt_tokens = self.estimate_prompt_tokens(messages)
      if (
          not force
          or not self.context_window
          or self.prompt_tokens <= self.compact_at()
      ):
        return True
    cut = len(messages) - 6
    while cut > 3 and messages[cut]["role"] == "tool":
      cut -= 1
    if cut < 10:
      return bool(cuts)
    try:
      notes = await self.stream(
          messages[:cut] + [{"role": "user", "content": SUMMARY_PROMPT}],
          [],
          "none",
          self.finish_margin,
      )
    except (openai.APIError, StreamCut, asyncio.TimeoutError) as exc:
      await self.session.log(
          f"context: notes failed ({str(exc)[:200] or 'out of time'})"
      )
      return bool(cuts)
    if notes.finish is None:
      await self.session.log(
          "context: the notes were cut short, so the turns are kept"
      )
      return bool(cuts)
    text = visible(notes.text)
    if not text:
      await self.session.log(
          "context: the notes came back empty, so the turns are kept"
      )
      return bool(cuts)
    if notes.finish == "length":
      text += "\n[the notes were cut off at the output limit]"
    messages[:] = (
        messages[:2]
        + [{
            "role": "user",
            "content": (
                "Your notes on the work so far (earlier turns were removed"
                " to save context):\n" + text
            ),
        }]
        + messages[cut:]
    )
    await self.session.log(f"context: replaced {cut - 2} messages with notes")
    self.prompt_tokens = self.estimate_prompt_tokens(messages)
    return True

  def cut_unread(self, messages: list[dict[str, Any]]) -> bool:
    """Truncates unread tool results as a last resort when context is full."""
    unread = [
        m for m in self.unread(messages) if len(m["content"]) > 2 * UNREAD_KEEP
    ]
    if not unread:
      return False
    share = None
    if self.context_window:
      rest = (
          self.estimate_prompt_tokens(messages)
          - sum(len(m["content"]) for m in unread) // 4
      )
      share = (self.compact_at() - rest) * 4 // len(unread)
    for m in unread:
      size = len(m["content"])
      keep = size // 2 if share is None or share >= size - 100 else share
      m["content"] = clip(m["content"], max(UNREAD_KEEP, keep))
    self.prompt_tokens = self.estimate_prompt_tokens(messages)
    return True

  # ---- tools ------------------------------------------------------------------

  async def run_tool(self, name: str, args: dict[str, Any]) -> str:
    """Dispatches a tool call by `name` and returns its clipped output."""
    await self.session.log(f"{name} {json.dumps(args)[:400]}")
    try:
      if name == "mcp_call":
        name, args = str(args.get("tool", "")), args.get("arguments") or {}
        args = json.loads(args) if isinstance(args, str) else args
        if name not in self.mcp:
          return f"error: no tool named {name!r}; use mcp_find"
      if name in self.mcp:
        server, t = self.mcp[name]
        raw = await server.call(t["name"], args)
        self.record_mcp_result(name, t["name"], raw)
        return clip(raw)
      if name == "mcp_find":
        return self.find_mcp(str(args.get("query", "")))
      handler = {
          "bash": self.bash,
          "read_file": self.read_file,
          "write_file": self.write_file,
          "edit_file": self.edit_file,
      }.get(name)
      if not handler:
        return f"error: there is no tool named {name}"
      raw = await handler(**args)
      self.last_result = raw[:TRACKED_RESULT_CHARS]
      return clip(raw)
    except taskbridge.TaskError as exc:
      raw = f"error: {exc}"
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        RuntimeError,
    ) as exc:
      raw = f"error: {type(exc).__name__}: {exc}"
    if name in self.mcp:
      self.record_mcp_result(name, self.mcp[name][1].get("name", ""), raw)
    else:
      self.last_result = raw[:TRACKED_RESULT_CHARS]
    return raw

  def record_mcp_result(self, key: str, bare: str, raw: str) -> None:
    """Stores a capped MCP result globally and under both tool names."""
    capped = raw[:TRACKED_RESULT_CHARS]
    self.last_result = capped
    self.last_mcp_result = capped
    self.mcp_results[key] = capped
    if bare:
      self.mcp_results[bare] = capped

  def known_mcp_names(self) -> set[str]:
    """Returns all registered MCP tool names (namespaced and bare)."""
    names = set(self.mcp)
    for _, t in self.mcp.values():
      bare = t.get("name")
      if bare:
        names.add(bare)
    return names

  def placeholder_source(self) -> str:
    """Returns the tracked result used to backfill placeholders."""
    return self.last_mcp_result or self.last_result

  async def _resolve_tool_name(
      self, text: str
  ) -> tuple[str, None] | tuple[None, str]:
    """Backfills exact MCP tool-name content with that tool's tracked result."""
    stripped = text.strip()
    if not stripped or stripped not in self.known_mcp_names():
      return text, None
    if stripped not in self.mcp_results:
      return (
          None,
          f"error: text is the MCP tool name {stripped!r}, not its result;"
          " call the tool first and write the value it returns",
      )
    source = self.mcp_results[stripped]
    if source.startswith("error:"):
      return (
          None,
          f"error: text is the MCP tool name {stripped!r}, not its result,"
          f" and the tool call failed ({source[:200]}); fix the error and"
          " re-run the tool, then write the actual returned value",
      )
    if not source.strip():
      return (
          None,
          f"error: text is the MCP tool name {stripped!r}, not its result,"
          " and the tool returned an empty result; re-run the tool and write"
          " the value it returns",
      )
    resolved = source.strip()
    await self.session.log(
        f"placeholder: tool-name backfill {stripped} ({len(source)} chars)"
    )
    return resolved, None

  async def resolve_placeholders(
      self, text: str
  ) -> tuple[str, None] | tuple[None, str]:
    """Substitutes tracked tool-result placeholders or MCP tool names in `text`.

    Returns `(resolved, None)` when safe to write, or `(None, error)` when a
    placeholder or known MCP tool name lacks a valid tracked result.
    """
    first = PLACEHOLDER_TOKEN.search(text)
    if not first:
      return await self._resolve_tool_name(text)
    source = self.placeholder_source()
    if not source:
      return (
          None,
          f"error: text contains placeholder {first.group(0)} but no tool"
          " result has been captured yet; call the tool first, then write the"
          " actual returned value",
      )
    if source.startswith("error:"):
      return (
          None,
          f"error: text contains placeholder {first.group(0)} but the last"
          f" tool result was an error ({source[:200]}); fix the error and"
          " re-run the tool, then write the actual returned value",
      )
    if PLACEHOLDER_TOKEN.fullmatch(text.strip()):
      resolved = source.strip()
      tokens = [first.group(0)]
    else:
      tokens = [m.group(0) for m in PLACEHOLDER_TOKEN.finditer(text)]
      resolved = PLACEHOLDER_TOKEN.sub(lambda _: source, text)
    unique = ", ".join(dict.fromkeys(tokens))[:120]
    await self.session.log(
        f"placeholder: substituted {unique} ({len(tokens)}x,"
        f" {len(source)} chars)"
    )
    return resolved, None

  def path(self, path: str) -> str:
    """Resolves `path` relative to the workdir if not absolute."""
    return (
        path
        if path.startswith("/")
        else posixpath.join(self.session.workdir, path)
    )

  async def bash(self, command: str, timeout_sec: int = 120) -> str:
    """Executes `command` with bash in the task container."""
    tokens = list(PLACEHOLDER_TOKEN.finditer(command))
    if tokens:
      assigned = {m.group(1).lower() for m in SHELL_ASSIGN.finditer(command)}
      unassigned = [
          m.group(0)
          for m in tokens
          if next(g for g in m.groups() if g).lower() not in assigned
      ]
      if unassigned:
        source = self.placeholder_source()
        detail = (
            f" Tracked tool result (first 500 chars):\n{source[:500]}"
            if source
            else " No tool result has been captured yet."
        )
        return (
            f"error: {unassigned[0]} is not a shell variable in this harness."
            " Use the actual value directly, quoted appropriately"
            f" (or use write_file).{detail}"
        )
    cap = int(self.session.limits.get("exec_timeout_sec") or 600)
    left = self.session.time_left()
    if left is not None:
      cap = min(cap, max(1, int(left - self.finish_margin)))
    result = await self.session.exec(
        command, taskbridge.positive_int(timeout_sec, 120, cap)
    )
    note = " (timed out)" if result.get("timed_out") else ""
    return (
        "exit code"
        f" {result['exit_code']}{note}\n{result['output'] or '(no output)'}"
    )

  async def read_file(self, path: str) -> str:
    """Reads a UTF-8 text file from `path` in the task container."""
    data = await self.session.read_file(self.path(path))
    if b"\0" in data[:8192]:
      return (
          f"{path} is a binary file ({len(data)} bytes); inspect it with bash"
          " (python3, unzip -l, ...)"
      )
    return data.decode("utf-8", "replace") or "(empty file)"

  async def write_file(
      self, path: str, content: str, append: bool = False
  ) -> str:
    """Writes or appends `content` to `path` in the task container."""
    content, err = await self.resolve_placeholders(content)
    if err:
      return err
    size = await self.session.write_file(
        self.path(path), content, append=bool(append)
    )
    return f"{path} now holds {size} bytes"

  async def edit_file(
      self, path: str, old_text: str, new_text: str, replace_all: bool = False
  ) -> str:
    """Replaces `old_text` with `new_text` in `path` inside the container."""
    new_text, err = await self.resolve_placeholders(new_text)
    if err:
      return err
    text = (await self.session.read_file(self.path(path))).decode("utf-8")
    count = text.count(old_text) if old_text else 0
    if count == 0:
      return f"error: old_text was not found in {path}"
    if count > 1 and not replace_all:
      return (
          f"error: old_text occurs {count} times in {path}; add context to"
          " make it unique, or set replace_all"
      )
    await self.session.write_file(
        self.path(path),
        text.replace(old_text, new_text, -1 if replace_all else 1),
    )
    return f"replaced {count if replace_all else 1} occurrence(s) in {path}"


# ---- phases ------------------------------------------------------------


async def recon(session: taskbridge.Session) -> str:
  """Runs the deterministic container reconnaissance; never fatal."""
  try:
    result = await session.exec(RECON, 60)
    text = result.get("output") or ""
  except taskbridge.TaskError:
    return ""
  budget = 6000 if COMPACT_AT_TOKENS >= 30000 else 2500
  return clip(text.strip(), budget)


def plan_objective(plan: str) -> str:
  """Extracts the plan's Objective section; '' when there is none."""
  m = re.search(r"^##\s*Objective\s*$(.*?)(?=^##\s|\Z)", plan, re.M | re.S)
  if not m:
    return ""
  text = m.group(1).strip()
  if re.match(r"(none|n/?a)\b", text, re.I):
    return ""
  return text


DELIVERABLE_EXTS = {
    "xlsx", "xls", "pdf", "md", "zip", "dxf", "csv", "json", "txt",
    "docx", "pptx", "png", "jpg", "jpeg", "svg", "html", "htm", "xml",
    "yaml", "yml", "ifc", "dwg", "step", "stp", "iges", "igs", "obj",
    "stl", "py", "ipynb", "tex", "rtf", "odt", "ods", "gif", "tif",
    "tiff", "bmp", "webp", "mp4", "wav", "mp3", "epub", "parquet",
}


PLACEHOLDER_PATH = re.compile(
    r"path/to|/to/|your[_-]|example|placeholder|template|sample[_-]?file"
    r"|<[^>]*>|\.\.\.|xxx|tbd|filename|output[_-]?file",
    re.I,
)
PLACEHOLDER_TOKEN = re.compile(
    r"(?<![\w$])\$(result|output)\b"
    r"|\$\{[ \t]*(result|output)[ \t]*\}"
    r"|\{\{[ \t]*(result|output)[ \t]*\}\}",
    re.I,
)
SHELL_ASSIGN = re.compile(r"(?:^|[\s;&|])(result|output)=", re.I)


def planned_deliverables(plan: str) -> list[str]:
  """Extracts the deliverable file paths the grader will read.

  Only the plan's Deliverables section counts. Placeholder paths a
  planner writes as examples (`/path/to/report.xlsx`, `<name>.pdf`)
  are dropped, as are harness-internal files (notes.md, .bak
  backups). Mentions of the same file at different specificity
  (`report.xlsx` vs `/app/output/report.xlsx`) collapse to the most
  specific path, so the gate checks one real target per deliverable.
  """
  m = re.search(
      r"^##\s*Deliverables\s*$(.*?)(?=^##\s|\Z)", plan, re.M | re.S
  )
  scope = m.group(1) if m else plan
  scope = re.sub(r"https?://\S+", "", scope)
  by_base: dict[str, str] = {}
  for token in re.findall(r"[A-Za-z0-9_./~\-]+\.[A-Za-z0-9]{1,5}", scope):
    token = token.strip("`'\"(),;:[]{}<>")
    if "://" in token or token.startswith(("http", "www.")):
      continue
    ext = token.rsplit(".", 1)[-1].lower()
    if ext not in DELIVERABLE_EXTS:
      continue
    base = posixpath.basename(token)
    if base.lower() in ("notes.md",) or base.endswith(".bak"):
      continue
    if PLACEHOLDER_PATH.search(token):
      continue
    kept = by_base.get(base)
    if kept is None or ("/" in token and "/" not in kept) or (
        "/" in token and len(token) > len(kept)
    ):
      by_base[base] = token
  return list(by_base.values())[:24]


async def missing_deliverables(
    engine: "Engine", paths: list[str]
) -> list[str]:
  """Returns planned paths with no non-empty file in the container."""
  if not paths:
    return []
  checks = "; ".join(
      "p={0}; f=\"$p\"; [ -s \"$f\" ] || "
      "f=$(find . -maxdepth 4 -name \"$(basename \"$p\")\" -size +0c "
      "| head -1); if [ -z \"$f\" ]; then echo \"MISSING $p\"; "
      "else case \"$p\" in *.xlsx|*.zip|*.docx|*.pptx) "
      "head -c2 \"$f\" | grep -q PK && echo \"OK $p\" || echo \"MISSING $p\";; "
      "*.pdf) head -c4 \"$f\" | grep -q %PDF && echo \"OK $p\" "
      "|| echo \"MISSING $p\";; *.dxf) head -c64 \"$f\" | grep -qi SECTION "
      "&& echo \"OK $p\" || echo \"MISSING $p\";; *) echo \"OK $p\";; esac; fi".format(
          "'" + p.replace("'", "'\\''") + "'"
      )
      for p in paths
  )
  try:
    out = await engine.bash(checks, 60)
  except Exception as exc:
    await engine.session.log(f"gate-check failed: {type(exc).__name__}")
    return []
  return [
      line[len("MISSING "):].strip()
      for line in out.splitlines()
      if line.startswith("MISSING ")
  ]


PACKAGE_SCRIPT = """
import os, shutil, sys, zipfile
planned = sys.argv[1:]
targets = [p for p in planned if p.lower().endswith(".zip")]
existing = []
for p in planned:
    if os.path.isfile(p) and os.path.getsize(p) > 0:
        existing.append(p)
    else:
        base = os.path.basename(p)
        for root, dirs, files in os.walk("."):
            if base in files:
                hit = os.path.join(root, base)
                if os.path.getsize(hit) > 0:
                    existing.append(hit)
                break
if not targets and existing:
    # No zip was planned, but deliverables are on disk: graders that
    # read an archive still get one, next to the files themselves.
    parent = os.path.dirname(existing[0]) or "."
    targets = [os.path.join(parent, "submission.zip")]
for target in targets:
    if os.path.isdir(target):
        shutil.rmtree(target)
    parent = os.path.dirname(target) or "."
    os.makedirs(parent, exist_ok=True)
    members = []
    for root, dirs, files in os.walk(parent):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
        for name in files:
            path = os.path.join(root, name)
            if os.path.abspath(path) == os.path.abspath(target):
                continue
            if name.endswith(".bak"):
                continue
            members.append(path)
    if not members:
        print("EMPTY", target)
        continue
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(members):
            zf.write(path, os.path.relpath(path, parent))
    print("PACKED", target, len(members), os.path.getsize(target))
"""


async def package_deliverables(
    engine: "Engine", planned: list[str]
) -> list[str]:
  """Rebuilds planned .zip deliverables deterministically.

  A zip the worker left as a directory, an empty file, or text is
  replaced by a real archive of the files sitting next to it (its
  output directory), so a complete set of deliverables is never
  lost to a packaging slip. Returns the zip paths rebuilt.
  """
  if not planned:
    return []
  script = "python3 - " + " ".join(
      "'" + p.replace("'", "'\\''") + "'" for p in planned
  ) + " <<'PLE_PACKAGE'\n" + PACKAGE_SCRIPT + "\nPLE_PACKAGE"
  try:
    out = await engine.bash(script, 120)
  except Exception as exc:
    await engine.session.log(f"package failed: {type(exc).__name__}")
    return []
  packed = [
      line.split()[1]
      for line in out.splitlines()
      if line.startswith("PACKED ")
  ]
  await engine.session.log(f"package: {out.strip()[:500]}")
  return packed


def conversation(system: str, prompt: str) -> list[dict[str, Any]]:
  """Creates the initial [system, user] message list for a phase."""
  return [
      {"role": "system", "content": system},
      {"role": "user", "content": prompt},
  ]


async def solve(session: taskbridge.Session) -> str:
  """Runs recon → plan → work → verify/fix → improve → finish."""
  print(
      f"task: workdir {session.workdir}, model {MODEL},"
      f" {len(session.mcp_servers)} MCP server(s)",
      file=sys.stderr,
  )
  engine = Engine(session)
  await engine.connect_mcp()
  total = session.time_left()
  minutes = int(total / 60) if total else "unlimited"
  work_tools = list(TOOLS) + engine.mcp_tools
  verify_tools = list(READ_ONLY) + engine.mcp_tools
  worker_system = WORKER.format(
      workdir=session.workdir, minutes=minutes, mcp=engine.mcp_note
  )
  task = session.instruction

  # Short tasks (kit smoke/MCP checks): worker first, then one bounded
  # verify/fix pass if time remains — it catches wrong-content writes
  # (e.g. an error message copied into a deliverable) that a lone worker
  # would ship.
  if total is not None and total < SHORT_TASK_SEC:
    messages = conversation(worker_system, task)
    # Reserve the last quarter of the budget for verify/fix: a worker left
    # to the finish margin can consume everything and ship a wrong file
    # unchecked.
    summary = await engine.converse(
        messages,
        work_tools,
        max(engine.finish_margin, total * 0.25),
        final=True,
        label="work",
    )
    left = session.time_left()
    if left is not None and left >= max(30.0, total * 0.10):
      verdict = await engine.converse(
          conversation(
              SHORT_VERIFIER.format(workdir=session.workdir),
              f"## Task\n{task}\n\n## The engineer's summary\n{summary}",
          ),
          verify_tools,
          engine.finish_margin,
          label="verify-short",
      )
      await session.log(f"verify-short: {verdict[:1000]}")
      left = session.time_left()
      if (
          verdict.strip("*_. \r\n\t").upper() != "PASS"
          and left is not None
          and left >= max(30.0, total * 0.08)
      ):
        gaps = verdict.strip() or (
            "the reviewer could not confirm the files; re-read the task,"
            " open each required file, and make its content exactly what"
            " the task asks for (a tool's returned value itself, never an"
            " error message or a field name)"
        )
        messages.append({
            "role": "user",
            "content": (
                "A reviewer checked your files and found these"
                f" gaps:\n{gaps}\n\nFix them, then reply with your"
                " updated summary."
            ),
        })
        summary = (
            await engine.converse(
                messages,
                work_tools,
                engine.finish_margin,
                final=True,
                label="fix-short",
            )
            or summary
        )
    return summary

  def share(frac: float) -> float:
    """Seconds-left threshold when `frac` of the total time remains."""
    return 0.0 if total is None else total * frac

  def time_for(until: float, need: float = 120) -> bool:
    """Whether at least `need` seconds remain before the `until` wrap-up."""
    left = session.time_left()
    return left is None or left - until >= need

  info = await recon(session)
  recon_block = f"\n\n## Container reconnaissance\n{info}" if info else ""

  plan = await engine.converse(
      conversation(
          PLANNER.format(workdir=session.workdir),
          task + recon_block,
      ),
      READ_ONLY,
      share(0.90),
      label="plan",
  )
  await session.log(f"plan: {plan[:1500]}")
  if not plan.strip():
    plan = (
        "## Deliverables\nAs the task states.\n\n## Hard constraints\n"
        "Every requirement the task states.\n\n## Objective\n"
        "none — compliance task.\n"
    )

  work = conversation(
      worker_system, f"{task}{recon_block}\n\n## Plan\n{plan}"
  )
  summary = await engine.converse(
      work, work_tools, share(0.30), final=True, label="work"
  )

  # Deliverables gate: a summary without the files on disk scores zero.
  # Check the planned paths deterministically and send the worker back
  # to write them before any verification round.
  planned = planned_deliverables(plan)
  await session.log(f"gate: planned={planned}")
  for gate_round in range(3):
    await package_deliverables(engine, planned)
    missing = await missing_deliverables(engine, planned)
    await session.log(f"gate: missing={missing}")
    # Gate-fix may borrow the verification budget: missing files
    # outrank content review, so run until the 20% line, not 30%.
    if not missing or not time_for(share(0.20)):
      break
    await session.log(
        f"gate-{gate_round + 1}: missing {', '.join(missing[:12])}"
    )
    work.append({
        "role": "user",
        "content": (
            "These planned deliverables are missing on disk or are"
            " not valid files of their format (empty or placeholder"
            " files do not count):\n"
            + "\n".join(f"- {p}" for p in missing)
            + "\n\nCreate each one now with your tools: write a Python"
            " script that builds the real file (openpyxl for xlsx,"
            " ezdxf for dxf, reportlab for pdf), run it, and confirm"
            " the file opens. Touching an empty file is not creating"
            " it. Do not reply with a summary until every file above"
            " exists with real content."
        ),
    })
    summary = (
        await engine.converse(
            work,
            work_tools,
            share(0.20),
            final=True,
            label=f"gate-fix-{gate_round + 1}",
        )
        or summary
    )

  async def verify(until: float, label: str) -> str:
    """Runs one fresh verifier conversation; returns its verdict text."""
    review = (
        f"## Task\n{task}\n\n## Plan\n{plan}\n\n## The engineer's"
        f" summary\n{summary}"
    )
    verdict = await engine.converse(
        conversation(VERIFIER.format(workdir=session.workdir), review),
        verify_tools,
        until,
        label=label,
    )
    await session.log(f"{label}: {verdict[:1500]}")
    return verdict

  def passed(verdict: str) -> bool:
    """Whether a verdict names no gaps (PASS alone, or empty)."""
    return verdict.strip("*_. \r\n\t").upper() in ("", "PASS")

  def explicit_pass(verdict: str) -> bool:
    """Whether the verifier actually said PASS (not merely failed)."""
    return verdict.strip("*_. \r\n\t").upper() == "PASS"

  verdict = ""
  for round_no in range(MAX_FIX_ROUNDS + 1):
    if not time_for(share(0.20)):
      break
    verdict = await verify(share(0.20), f"verify-{round_no + 1}")
    if passed(verdict) or round_no == MAX_FIX_ROUNDS:
      break
    if not time_for(share(0.08)):
      break
    work.append({
        "role": "user",
        "content": (
            "A reviewer checked your files and found these"
            f" gaps:\n{verdict}\n\nFix them, then reply with your updated"
            " summary."
        ),
    })
    summary = (
        await engine.converse(
            work, work_tools, share(0.08), final=True, label="fix"
        )
        or summary
    )

  # Last gate pass: verification may have spent its rounds on content
  # while files are still absent; missing files outrank every other fix.
  await package_deliverables(engine, planned)
  missing = await missing_deliverables(engine, planned)
  if missing and time_for(engine.finish_margin, need=60):
    await session.log(f"gate-final: missing {', '.join(missing[:12])}")
    work.append({
        "role": "user",
        "content": (
            "These deliverables are still missing on disk:\n"
            + "\n".join(f"- {p}" for p in missing)
            + "\n\nWrite them now, complete first versions, and"
            " confirm with `ls -la` before replying."
        ),
    })
    summary = (
        await engine.converse(
            work,
            work_tools,
            engine.finish_margin,
            final=True,
            label="gate-final",
        )
        or summary
    )

  objective = plan_objective(plan)
  if objective and explicit_pass(verdict) and time_for(share(0.08), need=300):
    left = session.time_left()
    if left is None or left >= share(0.18):
      work.append({
          "role": "user",
          "content": (
              f"{IMPROVER}\n\n## Objective from the plan\n{objective}"
          ),
      })
      improved = await engine.converse(
          work, work_tools, share(0.08), final=True, label="improve"
      )
      if improved:
        summary = improved
      if time_for(share(0.04)):
        verdict = await verify(share(0.04), "re-verify")
        if not passed(verdict) and time_for(engine.finish_margin):
          work.append({
              "role": "user",
              "content": (
                  "The improvement broke the verification:\n"
                  f"{verdict}\n\nRestore every deliverable from its .bak"
                  " backup (the verified version), confirm the files are"
                  " back in place, then reply with your final summary."
              ),
          })
          summary = (
              await engine.converse(
                  work,
                  work_tools,
                  engine.finish_margin,
                  final=True,
                  label="restore",
              )
              or summary
          )

  # Final deterministic packaging: whatever the phases left, a planned
  # zip ships as a real archive of its output directory.
  await package_deliverables(engine, planned)
  return summary or session.final_message


if __name__ == "__main__":
  taskbridge.run(solve)
