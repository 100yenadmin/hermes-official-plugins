"""Offline multi-turn cache-continuity rehearsal: per-call and session mode (no account credentials).

The real CLI and DirectSDK against a synthetic loopback Messages peer, six turns in each of eight
scenarios: per-call, a kept-alive session, and sessions restarted by the idle reaper, pool eviction
and a Hermes restart, a review fork on another model, a model swap and back, and a restart after
the first turn. At every request it checks that the prefix up to the previous request's last cache
marker replays byte-identically, that signed thinking replays, and that the caller's history is
untouched. That is wire continuity, not vendor cache hits, costs or real-model behaviour. Usage and
signatures are public synthetic fixtures; only compact hash receipts are printed. With
--subscription, native's account context is emulated with public fixtures; no account is used.
Run with --root pointing at exactly one DirectSDK checkout per Python process.
"""
import argparse
from collections import Counter
import copy
import hashlib
from http.server import ThreadingHTTPServer
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time

from directsdk_cache_wire import Peer as WirePeer, USAGE, content, cut, digest, nodes


LONG_NAME = "public_probe_" + "x" * 48  # 61 chars: native must use #57's deterministic alias.
LONG_ALIAS = LONG_NAME[:41] + "_" + hashlib.sha256(LONG_NAME.encode()).hexdigest()[:8]
TOOLS = [{"type": "function", "function": {"name": name, "description": "Public probe",
          "parameters": {"type": "object", "properties": {}}}}
         for name in ("probe", "probe2", LONG_NAME)]
SCENARIOS = {"S1": "per-call", "S2": "session alive", "S3": "idle restart",
             "S4": "LRU restart", "S5": "gateway restart", "S6": "review fork",
             "S7": "model swap and back", "S8": "restart after first and live mention turns",
             "S9": "effort changes every turn, reasoning off included",
             "S10": "a conversation that starts on a reasoning-off turn"}
# Hermes' reasoning per turn (its voice-turn route sends reasoning off for a voice note), and the effort native must
# think at: its launch effort, which only ever goes up within a conversation (S10's turn 2 rebuilds once).
REASONING = {"S9": [{"enabled": True, "effort": "high"}, {"enabled": False}, {"enabled": True, "effort": "high"},
                    {"enabled": True, "effort": "medium"}, {"enabled": True, "effort": "none"}, {"enabled": True, "effort": "high"}],
             "S10": [{"enabled": False}, {"enabled": True, "effort": "high"}, {"enabled": False},
                     {"enabled": True, "effort": "medium"}, {"enabled": True, "effort": "high"}, {"enabled": False}]}
NATIVE_EFFORT = {"S9": ["high"] * 6, "S10": ["low"] + ["high"] * 5}
SYSTEM = "PUBLIC SYNTHETIC SYSTEM\n" * 300
PUBLIC_EMAIL = "public@example.invalid"
PUBLIC_UUID = "00000000-0000-0000-0000-000000000000"
EMAIL_REMINDER = "The user's email address is"
# Hermes offers skill_view whenever skills exist (eva always does); a restart must replay the kept-alive opening byte for
# byte with it offered, while native's account context stays out of the wire.
TOOLS = TOOLS + [{"type": "function", "function": {"name": "skill_view", "description": "View a skill",
          "parameters": {"type": "object", "properties": {"name": {"type": "string"}}}}}]


class Peer(WirePeer):
    """The base SSE peer with a per-create script and distinct thinking signatures."""

    def do_GET(self):
        self.server.paths.append({"method": "GET", "path": self.path.split("?")[0]})
        self.send_error(501, "Unsupported method ('GET')")

    def do_POST(self):
        path = self.path.split("?")[0]
        self.server.paths.append({"method": "POST", "path": path})
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if path == "/v1/messages/count_tokens":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"input_tokens":100}')
            return
        if path != "/v1/messages":
            self.send_error(403)
            return
        self.server.wires.append(body)
        timing = {"text_writes": [], "message_stop": None}
        self.server.timings.append(timing)
        number = len(self.server.wires)
        self.server.signers[f"public-fixture-signature-{number}"] = body["model"]
        count = self.server.tool_count
        offered = {tool["name"].split("__")[-1]: tool["name"] for tool in body["tools"]}
        names = (LONG_ALIAS,) if self.server.long_tool else ("probe", "probe2")[:count]
        blocks = ([{"type": "thinking", "thinking": f"PUBLIC SYNTHETIC THINKING {number}",
                    "signature": f"public-fixture-signature-{number}"}] + [
            {"type": "tool_use", "id": f"toolu_public_{number}_{i}",
             "name": offered[name], "input": {}}
            for i, name in enumerate(names)]) if count else [
                {"type": "text", "text": f"PUBLIC SYNTHETIC ANSWER {number}"}]
        stop = "tool_use" if count else "end_turn"
        message = {"id": f"msg_public_{number}", "type": "message", "role": "assistant",
                   "model": body["model"], "content": [], "stop_reason": None,
                   "stop_sequence": None, "usage": USAGE}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def emit(event):
            if event["type"] == "message_stop":
                timing["message_stop"] = time.monotonic()
            if event.get("delta", {}).get("type") == "text_delta":
                if self.server.stream:
                    time.sleep(self.server.stream_gap)
                timing["text_writes"].append(time.monotonic())
            self.wfile.write(("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n").encode())
            self.wfile.flush()

        emit({"type": "message_start", "message": message})
        for index, block in enumerate(blocks):
            kind = block["type"]
            start = ({"type": kind, "thinking": "", "signature": ""} if kind == "thinking"
                     else {**block, "input": {}} if kind == "tool_use" else {"type": kind, "text": ""})
            emit({"type": "content_block_start", "index": index, "content_block": start})
            deltas = ([{"type": "thinking_delta", "thinking": block["thinking"]},
                       {"type": "signature_delta", "signature": block["signature"]}] if kind == "thinking"
                      else [{"type": "input_json_delta", "partial_json": json.dumps(block["input"])}]
                      if kind == "tool_use" else [{"type": "text_delta", "text": block["text"]}])
            if kind == "text" and self.server.stream:
                text = block["text"]
                width = (len(text) + 2) // 3
                deltas = [{"type": "text_delta", "text": text[i:i + width]}
                          for i in range(0, len(text), width)]
            for delta in deltas:
                emit({"type": "content_block_delta", "index": index, "delta": delta})
            emit({"type": "content_block_stop", "index": index})
        emit({"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": USAGE})
        emit({"type": "message_stop"})


def blocks(value):
    return [{"type": "text", "text": value}] if isinstance(value, str) else value


def block_receipt(block):
    if block is None:
        return None
    text = "".join(n.get("text", n.get("thinking", "")) for n in nodes(block))
    return {"type": block.get("type", "metadata"), "text_length": len(text),
            "sha256": digest(block)[:12]}


def divergence(old, new):
    """First differing header/message/block; never return raw synthetic content."""
    for section in ("tools", "system", "messages"):
        left, right = old.get(section, []), new.get(section, [])
        for i in range(max(len(left), len(right))):
            a = left[i] if i < len(left) else None
            b = right[i] if i < len(right) else None
            if a == b:
                continue
            receipt = {"section": section, "message_index": i if section == "messages" else None,
                       "header_index": i if section != "messages" else None}
            if section == "messages":
                ac, bc = blocks(a.get("content", [])) if a else [], blocks(b.get("content", [])) if b else []
                if a is None or b is None or a.get("role") != b.get("role"):
                    return {**receipt, "block_index": None, "old": block_receipt(a), "new": block_receipt(b)}
                for j in range(max(len(ac), len(bc))):
                    ab, bb = ac[j] if j < len(ac) else None, bc[j] if j < len(bc) else None
                    if ab != bb:
                        return {**receipt, "block_index": j, "old": block_receipt(ab), "new": block_receipt(bb)}
            return {**receipt, "block_index": None, "old": block_receipt(a), "new": block_receipt(b)}
    return None


class SessionLog(logging.Handler):
    def __init__(self):
        super().__init__()
        self.events = []

    def emit(self, record):
        message = record.getMessage()
        if message.startswith("session "):
            self.events.append(message)


def isolated_env(tmp, port, session, subscription=False):
    # Native prefetches macOS credentials even with an injected token. Shadow
    # its PATH-resolved `security` command so no real keychain item is read.
    commands = Path(tmp) / "bin"
    commands.mkdir(exist_ok=True)
    security = commands / "security"
    security.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    security.chmod(0o700)
    env = {"PATH": os.defpath, "HOME": tmp, "HERMES_HOME": tmp,
           "CLAUDE_CONFIG_DIR": str(Path(tmp) / "config"), "XDG_CONFIG_HOME": tmp,
           "ANTHROPIC_API_KEY": "sk-ant-public-offline-fixture",
           "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
           "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1",
           "DISABLE_ERROR_REPORTING": "1", "NO_PROXY": "127.0.0.1,localhost",
           "no_proxy": "127.0.0.1,localhost", "CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE": str(int(session))}
    env.update(PATH=str(commands) + os.pathsep + os.defpath, TMPDIR=tempfile.gettempdir())
    if subscription:
        env.pop("ANTHROPIC_API_KEY")
        # Tn() reads this cached account only when hl() selects OAuth. The
        # injected token defaults to inference-only scopes, so native needs no
        # profile fetch, refresh token or credential-store fixture.
        env.update(CLAUDE_CODE_OAUTH_TOKEN="fake-token",
                   CLAUDE_CODE_SUBSCRIPTION_TYPE="max")
        config = Path(env["CLAUDE_CONFIG_DIR"])
        config.mkdir(exist_ok=True)
        (config / ".claude.json").write_text(json.dumps({
            "hasCompletedOnboarding": True,
            "oauthAccount": {"accountUuid": PUBLIC_UUID, "emailAddress": PUBLIC_EMAIL,
                             "organizationUuid": PUBLIC_UUID}}), encoding="utf-8")
    env.update({key: "http://127.0.0.1:1" for key in
                ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")})
    return env


def scenario(native, binary, model, name, log, subscription=False, stream=False, stream_gap=0.3):
    session = name != "S1"
    report = {"pass": True, "name": SCENARIOS[name], "boundaries": [], "requests": 0,
              "main_requests": 0, "mismatches": 0, "system_messages": [], "kills": [], "receipts": []}
    admission = sys.modules[native.Admission.__module__]
    frame_first = admission._frame_first
    report["native_account_context_requests"] = 0

    def observe_context(messages, queried, memory=None):
        # Observe synthetic native input before dropping it; never keep the context text.
        report["native_account_context_requests"] += any(EMAIL_REMINDER in n.get("text", "") for n in nodes(messages))
        return frame_first(messages, queried, memory)

    previous, history = {}, [{"role": "system", "content": SYSTEM}]
    idle, cap = getattr(native, "SESSION_IDLE_SECONDS", None), getattr(native, "_session_cap", None)
    if session:
        native._session_shutdown()
        native._session_failures, native._session_off = 0, False
        native.SESSION_IDLE_SECONDS = 1.0 if name == "S3" else idle
        native._session_cap = (lambda: 1) if name == "S4" else cap
    log_start = len(log.events)
    with tempfile.TemporaryDirectory(prefix=f"cache-continuity-{name}-") as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Peer) as peer:
        peer.wires, peer.tool_count, peer.paths, peer.signers = [], 0, [], {}
        peer.timings, peer.stream, peer.stream_gap = [], stream, stream_gap
        worker = threading.Thread(target=peer.serve_forever, daemon=True)
        worker.start()
        env = isolated_env(tmp, peer.server_port, session, subscription)

        def new_client():
            return native.Client(command=str(binary), env=env, timeout=45)

        client = new_client()

        def request(messages, chosen_model, turn, round_number, tool_count, main=True, extra_body=None):
            peer.tool_count = tool_count
            peer.long_tool = main and round_number == 2
            original, start, logs = copy.deepcopy(messages), len(peer.wires), len(log.events)
            result = client.create(model=chosen_model, messages=messages, tools=TOOLS, stream=stream,
                                   **({"extra_body": extra_body} if extra_body is not None else {}))
            if stream:
                chunks, content_times = [], []
                for chunk in result:
                    chunks.append(chunk)
                    if chunk.choices[0].delta.content:
                        content_times.append(time.monotonic())
                result = chunks[-1]._response
                if tool_count == 0:
                    timing = peer.timings[-1]
                    early = sum(t < timing["message_stop"] for t in content_times)
                    span = content_times[-1] - content_times[0] if content_times else 0
                    writes = timing["text_writes"]
                    write_span = writes[-1] - writes[0] if writes else 0
                    incremental = early >= 2 and span >= 0.15
                    report.setdefault("stream_timing", []).append({
                        "turn": turn, "main": main, "content_chunks": len(content_times),
                        "before_message_stop": early, "content_span_seconds": span,
                        "peer_write_span_seconds": write_span,
                        "text_write_times": writes, "message_stop_time": timing["message_stop"],
                        "cadence": "incremental" if incremental else "single_burst", "pass": incremental})
                    report["pass"] &= incremental
            wires = peer.wires[start:]
            events = log.events[logs:]
            modes = [re.search(r" mode=(\S+)", e).group(1) for e in events if e.startswith("session step:")]
            mode = modes[-1] if modes else "session-fallback" if session else "per-call"
            for index, wire in enumerate(wires):
                # Native replays thinking signed by the model it is calling and drops the rest (S7's swap).
                expected = Counter(digest(content(n)) for n in nodes(original) if n.get("type") == "thinking"
                                   and peer.signers.get(n.get("signature")) == wire["model"])
                markers = [(i, j) for i, msg in enumerate(wire["messages"]) if isinstance(msg["content"], list)
                           for j, b in enumerate(msg["content"]) if "cache_control" in b]
                marker_count = sum("cache_control" in n for n in nodes(wire))
                prompt = content({key: wire[key] for key in ("tools", "system", "messages")})
                actual = Counter(digest(n) for n in nodes(prompt["messages"]) if n.get("type") == "thinking")
                replay = not (expected - actual)
                receipt = {"turn": turn, "round": round_number, "main": main, "model": chosen_model,
                           "upstream_index": start + index + 1, "mode": mode, "match": None,
                           "markers": markers, "marker_count": marker_count,
                           "message_marker_count": len(markers), "thinking_expected": sum(expected.values()),
                           "thinking_replay": replay, "continuity_checked": main,
                           "history_unchanged": messages == original,
                           "account_email_reminder": any(EMAIL_REMINDER in n.get("text", "")
                                                         for n in nodes(wire)),
                           "upstream_requests": len(wires)}
                # S7's first sonnet request starts a new model cache; returning to
                # opus must still extend the last prefix opus actually wrote.
                # S10's turn 2 moves to a native launched higher: native's effort row near the top changes, a
                # one-time rewrite, which is the price of never thinking less than asked.
                exempt = main and ((name == "S7" and turn == 3) or (name == "S10" and turn == 2)) and round_number == 1
                receipt["exempt"] = exempt
                if main and chosen_model in previous and not exempt:
                    old, at, old_turn = previous[chosen_model]
                    try:
                        candidate = cut(prompt, at)
                    except (IndexError, TypeError):
                        candidate = prompt
                    receipt.update(match=candidate == old, compared_to_turn=old_turn,
                                   old_marker=at, old_prefix_sha256=digest(old),
                                   replayed_prefix_sha256=digest(candidate))
                    if not receipt["match"]:
                        receipt["divergence"] = divergence(old, candidate)
                        report["mismatches"] += 1
                if main and markers:
                    previous[chosen_model] = cut(prompt, markers[-1]), markers[-1], turn
                # Auxiliary requests retain observations, but the spec's prefix,
                # marker and thinking checks apply to the main conversation only.
                valid = len(wires) == 1 and messages == original
                if main:
                    valid = (valid and replay and marker_count <= 4
                             and 1 <= len(markers) <= 2 and receipt["match"] is not False)
                if session:
                    valid = valid and len(modes) == 1 and "session-fallback" != mode
                if name in REASONING and main:
                    # Thinking never toggles, and the request carries the native's launch effort (never less than
                    # the turn asked) at the top level and in native's sticky per-message effort row.
                    receipt["thinking"] = wire.get("thinking")
                    receipt["effort"] = (wire.get("output_config") or {}).get("effort")
                    # Every row that carries an effort (native's per-message effort rows are sticky from the next
                    # user turn), by message index.
                    receipt["row_efforts"] = [[i, m["output_config"].get("effort")] for i, m in enumerate(wire["messages"])
                                              if isinstance(m.get("output_config"), dict)]
                    tail = wire["messages"][-1] if wire["messages"] else {}
                    receipt["tail_effort"] = (tail.get("output_config") or {}).get("effort") if tail.get("role") == "system" else None
                    want = NATIVE_EFFORT[name][turn - 1]
                    # Never less than asked, and every effort the request names (top level and native's sticky
                    # per-message rows) is the native's own, so the prefix bytes never change.
                    receipt["effort_ok"] = (receipt["thinking"] == {"type": "adaptive", "display": "summarized"}
                                            and receipt["effort"] == want
                                            and bool(receipt["row_efforts"])
                                            and all(e == want for _, e in receipt["row_efforts"]))
                    valid = valid and receipt["effort_ok"]
                receipt["valid"] = valid
                report["pass"] &= valid
                report["receipts"].append(receipt)
                if main and round_number == 1:
                    boundary = {k: receipt[k] for k in ("turn", "match", "mode", "exempt")}
                    for k in ("divergence", "compared_to_turn", "old_prefix_sha256", "replayed_prefix_sha256"):
                        if k in receipt:
                            boundary[k] = receipt[k]
                    if name == "S3" or (turn > 1 and name in ("S4", "S5")) or (name == "S8" and turn in (2, 4)):
                        boundary["mode_expected"] = "cold or rebuild:*"
                        boundary["mode_ok"] = mode == "cold" or mode.startswith("rebuild:")
                    elif name == "S10" and turn == 2:
                        boundary["mode_expected"], boundary["mode_ok"] = "rebuild:effort", mode == "rebuild:effort"
                    elif (name in ("S2", "S6", "S9") and turn > 1) or (name in ("S8", "S10") and turn > 2):
                        boundary["mode_expected"], boundary["mode_ok"] = "reused", mode == "reused"
                    report["pass"] &= boundary.get("mode_ok", True)
                    report["boundaries"].append(boundary)
                    if name == "S8" and turn in (2, 4):
                        report[f"turn_{turn}_boundary"] = boundary
                for i, msg in enumerate(wire["messages"]):
                    if msg.get("role") == "system":
                        value = msg["content"]
                        text = value if isinstance(value, str) else "".join(b.get("text", "") for b in value)
                        report["system_messages"].append({"turn": turn, "round": round_number,
                            "main": main, "upstream_index": start + index + 1, "message_index": i,
                            "length": len(text), "sha256": hashlib.sha256(text.encode()).hexdigest()[:12]})
            if not wires:
                report["pass"] = False
                report["receipts"].append({"turn": turn, "round": round_number, "main": main,
                                           "upstream_requests": 0, "history_unchanged": messages == original})
            assistant = result.choices[0].message.model_dump()
            # Also check that the scripted assistant really traversed the tool path.
            if len(assistant.get("tool_calls") or []) != tool_count:
                report["pass"] = False
                report.setdefault("shape_errors", []).append({"turn": turn, "round": round_number,
                    "expected_tool_calls": tool_count, "actual_tool_calls": len(assistant.get("tool_calls") or [])})
            if peer.long_tool:
                restored = [c["function"]["name"] for c in assistant.get("tool_calls") or []] == [LONG_NAME]
                report.setdefault("long_tool_round_trips", []).append({"turn": turn, "pass": restored})
                report["pass"] &= restored
            return assistant

        admission._frame_first = observe_context
        try:
            for turn in range(1, 7):
                if turn > 1:
                    if name == "S3":
                        time.sleep(1.5)
                    if name in ("S5",) or (name == "S8" and turn in (2, 4)):
                        native._session_shutdown()
                        client.close()
                        client = new_client()
                    if name == "S4":
                        request([{"role": "system", "content": SYSTEM},
                                 {"role": "user", "content": f"Unrelated public conversation {turn}"}],
                                model, turn, 0, 0, main=False)
                    if name == "S6" and turn == 4:
                        request(copy.deepcopy(history) + [{"role": "user", "content": "Review the above."}],
                                "claude-sonnet-5", turn, 0, 0, main=False)
                question = f"Public main question {turn}: run the probes."
                if name == "S8" and turn == 3:
                    question += " Recalled memory: rendered at @600 DPI."
                history.append({"role": "user", "content": question})
                chosen_model = "claude-sonnet-5" if name == "S7" and turn in (3, 4) else model
                for round_number, tool_count in enumerate((2, 1, 1, 0), 1):
                    assistant = request(history, chosen_model, turn, round_number, tool_count,
                                        extra_body={"reasoning": REASONING[name][turn - 1]} if name in REASONING else None)
                    history.append(assistant)
                    history.extend({"role": "tool", "tool_call_id": call["id"],
                                    "content": (f"Public synthetic result turn {turn} round {round_number}\n" * 100)[:2048]}
                                   for call in assistant.get("tool_calls") or [])
                print(f"{name} turn {turn}/6: mismatches={report['mismatches']}", file=sys.stderr, flush=True)
        except Exception as error:
            report.update({"pass": False, "stopped": True,
                           "error": {"type": type(error).__name__, "message": str(error)}})
        finally:
            client.close()
            if session:
                native._session_shutdown()
                native.SESSION_IDLE_SECONDS, native._session_cap = idle, cap
            admission._frame_first = frame_first
            peer.shutdown()
            worker.join(timeout=5)
            report["requests"] = len(peer.wires)
            report["account_email_reminder_requests"] = sum(
                any(EMAIL_REMINDER in n.get("text", "") for n in nodes(wire)) for wire in peer.wires)
            if name == "S8":
                live = next((b for b in report["boundaries"] if b["turn"] == 3), {})
                rebuilt = report.get("turn_4_boundary", {})
                mention_bytes = {}
                for receipt in report["receipts"]:
                    if receipt.get("round") != 1 or receipt.get("turn") not in (3, 4):
                        continue
                    if not receipt.get("upstream_index"):
                        continue
                    wire = peer.wires[receipt["upstream_index"] - 1]
                    rows = [row for row in wire["messages"] if row["role"] == "user"
                            and any("@600 DPI" in node.get("text", "") for node in nodes(row))]
                    if len(rows) == 1:
                        mention_bytes[receipt["turn"]] = json.dumps(content(rows[0]), ensure_ascii=False,
                                                                  separators=(",", ":")).encode("utf-8")
                report["live_mention_row_byte_match"] = (len(mention_bytes) == 2
                                                         and mention_bytes[3] == mention_bytes[4])
                report["live_mention_replay_match"] = (report["live_mention_row_byte_match"]
                    and live.get("mode") == "reused"
                    and rebuilt.get("mode_ok") is True and rebuilt.get("match") is True
                    and not any("The user @-mentioned" in node.get("text", "")
                                for wire in peer.wires for node in nodes(wire)))
                report["pass"] &= report["live_mention_replay_match"]
            if subscription:
                report["subscription_emulated"] = report["native_account_context_requests"] > 0
                report["pass"] &= report["subscription_emulated"] and report["account_email_reminder_requests"] == 0
            report["peer_paths"] = peer.paths
            report["main_requests"] = sum(r["main"] for r in report["receipts"])
            report["kills"] = [e for e in log.events[log_start:] if e.startswith("session kill:")]
            report["fallbacks"] = [e for e in log.events[log_start:] if e.startswith("session fallback:")]
    return report


def run_isolated(args):
    root, binary = args.root.resolve(), args.binary.resolve()
    subscription = getattr(args, "subscription", False)
    sys.path.insert(0, str(root))
    spec = importlib.util.spec_from_file_location("cache_continuity_directsdk", root / "directsdk.py")
    native = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(native)
    log = SessionLog()
    logger = logging.getLogger(native.__name__)
    logger.addHandler(log)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    # Even --version runs with a fake HOME; no real CLI config is consulted.
    with tempfile.TemporaryDirectory(prefix="cache-continuity-version-") as tmp:
        version = subprocess.check_output([str(binary), "--version"], env=isolated_env(tmp, 1, False),
                                          stdin=subprocess.DEVNULL, text=True, timeout=15).strip()
    output = {"native_version": version, "native_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
              "root": str(root), "model": args.model,
              "subscription": subscription,
              "stream": args.stream, "stream_gap": args.stream_gap,
              "synthetic_usage_not_cache_measurement": True, "scenarios": {}}
    for name in args.only:
        if name != "S1" and not hasattr(native, "_session_checkout"):
            output["scenarios"][name] = {"pass": None, "skipped": "root has no session mode"}
            continue
        try:
            output["scenarios"][name] = scenario(native, binary, args.model, name, log, subscription,
                                                  args.stream, args.stream_gap)
        except OSError as error:
            output["scenarios"][name] = {"pass": False, "stopped": True,
                "error": {"type": type(error).__name__, "message": str(error)}}
        if output["scenarios"][name].get("stopped"):
            break  # Binding/spawn/runtime failures are not grounds for a workaround.
    logger.removeHandler(log)
    return output


def run(args):
    # Setup helpers may read Hermes settings in the Python process itself, before
    # spawning native. Isolate that process too, not just Client's child env.
    with tempfile.TemporaryDirectory(prefix="cache-continuity-runner-") as tmp:
        saved = dict(os.environ)
        env = isolated_env(tmp, 1, False)
        env.update(TMPDIR=tempfile.gettempdir(), HERMES_DISABLE_LAZY_INSTALLS="1")
        # Windows: without SystemRoot this process cannot even import asyncio (Winsock), and the native child
        # takes its Windows essentials from here; keep them, as the plugin does for every child.
        env.update({k: v for k, v in saved.items() if k.upper() in ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT")})
        os.environ.clear()
        os.environ.update(env)
        try:
            return run_isolated(args)
        finally:
            os.environ.clear()
            os.environ.update(saved)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--model", default="claude-opus-5-5")
    parser.add_argument("--subscription", action="store_true",
                        help="emulate a subscription login offline using public account fixtures")
    parser.add_argument("--stream", action="store_true", help="check paced content delivery as well as continuity")
    parser.add_argument("--stream-gap", type=float, default=0.3,
                        help="seconds between text deltas; use 0 as a single-burst negative control")
    parser.add_argument("--only", default=",".join(SCENARIOS), help="comma-separated scenario ids, e.g. S3,S5")
    args = parser.parse_args()
    args.only = args.only.split(",")
    if not args.only or any(name not in SCENARIOS for name in args.only):
        parser.error("--only must select S1 through S10")
    result = run(args)
    print(json.dumps(result, indent=2))
    sys.exit(int(any(s["pass"] is False for s in result["scenarios"].values())))
