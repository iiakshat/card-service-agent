"""Check Gemini can do what the agent needs, before building on it.

    python scripts/gemini_probe.py              # list models, pick one, run the checks
    python scripts/gemini_probe.py MODEL_NAME   # run the checks on that model

Reads GEMINI_API_KEY from the environment or from card-agent/.env.
Never prints the key.
"""
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
THINKING = os.getenv("PROBE_THINKING")      # e.g. minimal | low | medium; unset = model default


def load_env():
    f = ROOT / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def step(name, fn):
    t0 = time.perf_counter()
    try:
        out = fn()
        print(f"PASS  {name}  ({(time.perf_counter() - t0) * 1000:.0f} ms)")
        return out
    except Exception as e:
        print(f"FAIL  {name}: {type(e).__name__}: {str(e)[:400]}")
        sys.exit(1)


def main():
    load_env()
    if not os.getenv("GEMINI_API_KEY"):
        print("FAIL  no GEMINI_API_KEY in environment or .env")
        sys.exit(1)

    from google import genai
    from google.genai import types

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

    def list_models():
        names = []
        for m in client.models.list():
            actions = getattr(m, "supported_actions", None) or []
            if "gemini" in m.name and (not actions or "generateContent" in actions):
                names.append(m.name.removeprefix("models/"))
        return names

    models = step("1. key works, list models", list_models)
    print("      models:", ", ".join(models))
    model = sys.argv[1] if len(sys.argv) > 1 else next(
        (m for pref in ("pro", "flash") for m in models if pref in m and "preview" not in m and "image" not in m
         and "tts" not in m and "live" not in m and "embedding" not in m), models[0])
    print("      using:", model)

    print("      thinking_level:", THINKING or "(model default)")

    def plain():
        cfg = types.GenerateContentConfig(thinking_config=types.ThinkingConfig(thinking_level=THINKING)) if THINKING else None
        r = client.models.generate_content(model=model, contents="Reply with the single word: ok", config=cfg)
        assert r.text and "ok" in r.text.lower(), r.text
        return r

    step("2. plain call", plain)

    search = types.FunctionDeclaration(
        name="search_policy", description="Search the bank's policy corpus. Always use before answering.",
        parameters_json_schema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]})
    submit = types.FunctionDeclaration(
        name="submit_answer", description="Give the final answer to the customer. Call exactly once, at the end.",
        parameters_json_schema={
            "type": "object",
            "properties": {
                "behaviour": {"type": "string", "enum": ["answer", "refuse"]},
                "claims": {"type": "array", "items": {"type": "object", "properties": {
                    "text": {"type": "string"}, "sources": {"type": "array", "items": {"type": "string"}}},
                    "required": ["text", "sources"]}},
            },
            "required": ["behaviour", "claims"]})
    config = types.GenerateContentConfig(
        system_instruction="You answer card questions only from search_policy results. Cite excerpt ids. "
                           "Finish by calling submit_answer.",
        tools=[types.Tool(function_declarations=[search, submit])],
        tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(mode="ANY")),
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        thinking_config=types.ThinkingConfig(thinking_level=THINKING) if THINKING else None,
    )
    contents = [types.Content(role="user", parts=[types.Part(text="What is the markup if I use my card in Singapore?")])]

    def first_call():
        r = client.models.generate_content(model=model, contents=contents, config=config)
        calls = r.function_calls or []
        assert calls, f"no function call; finish={r.candidates[0].finish_reason} text={r.text!r}"
        print(f"      model called: {[(c.name, dict(c.args or {})) for c in calls]}")
        print(f"      thought signature attached: {any(p.thought_signature for p in r.candidates[0].content.parts)}")
        return r

    r1 = step("3a. forced tool call (search_policy)", first_call)

    def loop():
        """Same shape as the real agent: up to 4 turns, then it must have submitted."""
        r = r1
        for turn in range(4):
            contents.append(r.candidates[0].content)          # unchanged, so thought signatures go back
            calls = r.function_calls or []
            final = next((c for c in calls if c.name == "submit_answer"), None)
            if final is not None:
                print(f"      submitted after {turn + 1} model turns")
                return r, dict(final.args)
            results = []
            for c in calls:
                payload = {"excerpts": '<policy_excerpt id="POL-FEE-007 all">\n# Fees and Charges Schedule\n'
                                       '| Charge | Amount |\n| Foreign currency markup | 3.5% |\n| Cash advance | 2.5% of amount, minimum 500 |\n'
                                       '</policy_excerpt>'}
                results.append(types.Part.from_function_response(name=c.name, response=payload, id=c.id))
            contents.append(types.Content(role="user", parts=results))
            t0 = time.perf_counter()
            r = client.models.generate_content(model=model, contents=contents, config=config)
            print(f"      turn {turn + 2}: {[c.name for c in (r.function_calls or [])]} "
                  f"({(time.perf_counter() - t0) * 1000:.0f} ms, thinking tokens {r.usage_metadata.thoughts_token_count})")
            assert r.function_calls, f"no call; finish={r.candidates[0].finish_reason}"
        return r, None

    r2, answer = step("3b. tool loop until submit (max 4 turns)", loop)

    def check_answer():
        assert answer is not None, "model never called submit_answer after one search"
        print("      submit_answer args:", json.dumps(answer)[:300])
        assert answer["behaviour"] in ("answer", "refuse")
        assert answer["claims"] and all(c.get("sources") for c in answer["claims"]), "uncited claim"
        assert any("3.5" in c["text"] for c in answer["claims"]), "figure missing"
        assert any("POL-FEE-007" in s for c in answer["claims"] for s in c["sources"]), "cite missing"

    step("4. structured final answer via submit_answer (schema, citation, figure)", check_answer)

    u = r2.usage_metadata
    print(f"      tokens last call: prompt={u.prompt_token_count} output={u.candidates_token_count} "
          f"thinking={u.thoughts_token_count} cached={u.cached_content_token_count}")
    print(f"\nALL CHECKS PASSED on {model}")


if __name__ == "__main__":
    main()
