import ollama
from finllm import config


def _traced_chat(name, model, messages, inputs, **kwargs):
    """One Ollama call, recorded as an LLM span (inputs, output, tokens, time)."""
    from finllm.agent.tracing import span
    with span(name, "LLM", inputs, model=model) as s:
        reply = ollama.chat(model=model, messages=messages, **kwargs)
        msg = reply["message"]
        s.set_tokens(reply.get("prompt_eval_count"), reply.get("eval_count"))
        calls = [{"name": c["function"]["name"], "arguments": dict(c["function"]["arguments"] or {})}
                 for c in (msg.get("tool_calls") or [])]
        s.set_outputs({"content": msg.get("content") or "", "tool_calls": calls})
        return msg, calls


def ask_llm(prompt, system=None, model=None, thinking=False):
    """Send a prompt to a local Qwen model and return a clean answer.

    thinking=False: fast instruct model, reasoning switched off (narratives, query rewriting).
    thinking=True:  thinking model; it reasons first, Ollama returns that reasoning separately,
                    and only the final answer is returned (regulation Q&A, where accuracy matters most).
    """
    model = model or (config.QA_MODEL if thinking else config.LLM_MODEL)
    if thinking:
        messages = ([{"role": "system", "content": system}] if system else []) + \
                   [{"role": "user", "content": prompt}]
        # Reasoning uses tokens too, so allow a longer output and a larger context window
        options = {"temperature": 0, "num_predict": 4096, "num_ctx": 12288}
        msg, _ = _traced_chat("ask_llm", model, messages, {"system": system, "prompt": prompt, "thinking": True},
                              think=True, options=options)
    else:
        # "/no_think" goes in the system message so Qwen treats it as a setting, not text
        messages = [{"role": "system", "content": "/no_think\n" + (system or "")},
                    {"role": "user", "content": prompt}]
        options = {"temperature": 0, "num_predict": 700, "num_ctx": 8192}
        msg, _ = _traced_chat("ask_llm", model, messages, {"system": system, "prompt": prompt, "thinking": False},
                              think=False, options=options)

    text = msg["content"] or ""
    # Safety nets: drop any leaked thinking, and any echoed switch
    if "</think>" in text:
        text = text.split("</think>", 1)[1]
    return text.replace("/no_think", "").strip()


def chat_json(prompt, schema, model=None, num_predict=800):
    """Ask for a reply that must match a JSON schema (Ollama structured output). Returns a dict,
    or {} if the reply could not be parsed. The schema keeps the answer short and always complete."""
    import json
    model = model or config.LLM_MODEL
    messages = [{"role": "system", "content": "/no_think"}, {"role": "user", "content": prompt}]
    options = {"temperature": 0, "num_predict": num_predict, "num_ctx": 12288}
    msg, _ = _traced_chat("chat_json", model, messages, {"prompt": prompt[-3000:]},
                          format=schema, think=False, options=options)
    try:
        return json.loads(msg.get("content") or "")
    except json.JSONDecodeError:
        return {"_raw": msg.get("content") or ""}      # cut off or malformed: caller may salvage it


def chat_tools(messages, tools, model=None, num_predict=900):
    """One step of a tool-using conversation. Returns (content, tool_calls) where tool_calls is a
    list of {"name", "arguments"}. The model decides whether to call tools or answer."""
    model = model or config.LLM_MODEL
    options = {"temperature": 0, "num_predict": num_predict, "num_ctx": 12288}
    msg, calls = _traced_chat("agent_step", model, messages, {"messages": messages[-3:], "n_messages": len(messages)},
                              tools=tools, think=False, options=options)
    text = msg.get("content") or ""
    if "</think>" in text:
        text = text.split("</think>", 1)[1]
    return text.strip(), calls
