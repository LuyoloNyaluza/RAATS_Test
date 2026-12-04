"""Show what a model really returns for ONE Analyst prompt. Save as src/agents/analyst_probe.py.

    python -m src.agents.analyst_probe gemma4:12b
    python -m src.agents.analyst_probe gemma4:12b --think0     # thinking switched off
    python -m src.agents.analyst_probe gemma4:12b --json       # plain JSON mode instead of the schema

Use it when a model gives 'Failed to parse LLM output' (an empty, cut-off or non-JSON answer) or is very slow.
It prints how many tokens were generated, why generation stopped, and the start and end of the raw output.
done_reason 'length' means the 700-token cap was reached before the JSON was finished.
"""
import sys
import time

from src.agents import analyst as A
from src.agents import compare_analyst_decision as D


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    if not args:
        sys.exit("usage: python -m src.agents.analyst_probe MODEL [--think0] [--json]")
    model = args[0]
    think0 = "--think0" in argv
    if "--json" in argv:
        A._SCHEMA_FORMAT_SUPPORTED = False

    original = A.ollama.generate

    def spy(**kwargs):
        t0 = time.time()
        if think0:
            kwargs["think"] = False          # needs a recent ollama client and server
        response = original(**kwargs)
        text, thinking = response.get("response") or "", response.get("thinking") or ""
        print(f"\nseconds:           {time.time() - t0:.1f}")
        print(f"done_reason:       {response.get('done_reason')}   (length = hit the token cap)")
        sec = lambda k: (response.get(k) or 0) / 1e9
        print(f"load / prompt / generate seconds: {sec('load_duration'):.1f} / {sec('prompt_eval_duration'):.1f} / {sec('eval_duration'):.1f}")
        print(f"prompt tokens:     {response.get('prompt_eval_count')}")
        print(f"generated tokens:  {response.get('eval_count')}   (cap {A.ANALYST_NUM_PREDICT})")
        print(f"thinking chars:    {len(thinking)}   response chars: {len(text)}")
        if thinking:
            print("thinking starts:  ", thinking[:200].replace("\n", " "))
        print("response starts:  ", text[:300].replace("\n", " "))
        print("response ends:    ", text[-200:].replace("\n", " "))
        return response

    A.ollama.generate = spy
    case = next(c for c in D.cases() if c["backdrop"] == "aligned" and c["scenario"]["name"] == "inv-pos-probe-dropped")
    out = A.analyze_market(D._state(case), model_name=model)
    print("\nsignal:", out["signal"], "| confidence:", out["confidence"], "| invalid:", out["analyst_invalid"],
          "| flags:", out["analyst_validation_flags"])
    print("justification:", out["llm_analysis"])
    print("labels:", out["analyst_labels"])


if __name__ == "__main__":
    main(sys.argv[1:])
