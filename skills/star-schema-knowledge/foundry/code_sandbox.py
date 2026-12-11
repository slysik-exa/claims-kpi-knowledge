"""Child process for Code Mode. Runs the scripts the model writes, with a small API.

One process per conversation: variables a script defines are still there for the next script, like a notebook.
Each API call is sent to the parent (star_agent.CodeSandbox) as a JSON line on stdout and answered on stdin, so the
real tools, their guards and their credentials stay in the parent. This process gets no credentials and no
endpoints; scripts get no file access, and can import only the modules below, as proxies that hold their functions
and classes but no other modules.

Protocol (one JSON object per line):
  parent -> child   {"code": "..."}                          then one {"result": ...} per call
  child  -> parent  {"call": name, "args": [...], "kwargs": {...}} ... then {"done": true, "output": "...", "error": ...}
"""
import builtins
import collections
import datetime
import io
import itertools
import json
import math
import re
import statistics
import sys
import traceback
import types

import yaml

RPC_IN, RPC_OUT = sys.stdin, sys.stdout
API = ["search_star_knowledge", "get_knowledge", "read_skill_file", "profile_silver", "validate_drafts", "submit_plan"]
SAFE_BUILTINS = ["abs", "all", "any", "bool", "dict", "divmod", "enumerate", "filter", "float", "frozenset", "int",
                 "isinstance", "len", "list", "map", "max", "min", "next", "range", "repr", "reversed", "round", "set",
                 "slice", "sorted", "str", "sum", "tuple", "zip", "Exception", "ValueError", "KeyError", "TypeError",
                 "IndexError", "StopIteration", "ZeroDivisionError", "AttributeError", "RuntimeError"]


def proxy(module, only=None):
    """The module's public functions and classes, without the modules it imports (re.enum.sys would reach os)."""
    names = only or [k for k in vars(module) if not k.startswith("_")]
    return types.SimpleNamespace(**{k: getattr(module, k) for k in names
                                    if not isinstance(getattr(module, k), types.ModuleType)})


MODULES = {m.__name__: proxy(m) for m in (json, re, math, statistics, collections, itertools, datetime)}
MODULES["yaml"] = proxy(yaml, ["safe_load", "safe_dump", "YAMLError"])


def _import(name, globals=None, locals=None, fromlist=(), level=0):  # noqa: A002 - the signature of __import__
    root = name.split(".")[0]
    if level or root not in MODULES:
        raise ImportError(f"only {', '.join(sorted(MODULES))} can be imported")
    return MODULES[root]


class _Stop(Exception):
    pass


def _exit(*_):
    raise _Stop()


def _call(name):
    def api(*args, **kwargs):
        RPC_OUT.write(json.dumps({"call": name, "args": args, "kwargs": kwargs}) + "\n")
        RPC_OUT.flush()
        return json.loads(RPC_IN.readline())["result"]
    api.__name__ = name
    return api


def parse_yaml(text):
    return yaml.safe_load(text)


def spec(doc):
    """The YAML specification of a knowledge document (its content after 'Specification (YAML):'), parsed."""
    content = (doc or {}).get("content") or ""
    return yaml.safe_load(content.split("Specification (YAML):", 1)[1]) if "Specification (YAML):" in content else None


def main() -> None:
    out = [io.StringIO()]

    def _print(*args, sep=" ", end="\n", **_):
        builtins.print(*args, sep=sep, end=end, file=out[0])

    safe = dict({n: getattr(builtins, n) for n in SAFE_BUILTINS}, print=_print, exit=_exit, quit=_exit,
                __import__=_import)
    env = {"__builtins__": safe, **MODULES, "parse_yaml": parse_yaml, "spec": spec, **{n: _call(n) for n in API}}
    for line in RPC_IN:
        code = json.loads(line)["code"]
        out[0] = io.StringIO()
        error = None
        try:
            exec(compile(code, "<run_code>", "exec"), env)  # noqa: S102 - checked by the parent: star_agent.check_code
        except _Stop:
            pass
        except BaseException as e:  # noqa: BLE001 - report every failure to the model
            line_no = next((f.lineno for f in reversed(traceback.extract_tb(e.__traceback__))
                            if f.filename == "<run_code>"), None)
            error = f"{type(e).__name__}: {e}" + (f" (line {line_no})" if line_no else "")
        RPC_OUT.write(json.dumps({"done": True, "output": out[0].getvalue(), "error": error}) + "\n")
        RPC_OUT.flush()


if __name__ == "__main__":
    main()
