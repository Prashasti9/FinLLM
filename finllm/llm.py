import ollama
from finllm import config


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
        reply = ollama.chat(model=model, messages=messages, think=True, options=options)
    else:
        # "/no_think" goes in the system message so Qwen treats it as a setting, not text
        messages = [{"role": "system", "content": "/no_think\n" + (system or "")},
                    {"role": "user", "content": prompt}]
        options = {"temperature": 0, "num_predict": 700, "num_ctx": 8192}
        reply = ollama.chat(model=model, messages=messages, think=False, options=options)

    text = reply["message"]["content"]
    # Safety nets: drop any leaked thinking, and any echoed switch
    if "</think>" in text:
        text = text.split("</think>", 1)[1]
    return text.replace("/no_think", "").strip()
