import argparse
import json
import logging
import re
import typing
from bisect import bisect_right
from collections import Counter
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import (
    Dict,
    List,
    Optional,
    Set,
    Tuple,
)
from urllib.parse import urlparse

import joblib
import matplotlib.pyplot as plt
import pandas as pd
import pydash
import pytz
import toml
from aw_client import ActivityWatchClient
from aw_core.models import Event
from aw_transform import filter_period_intersect, flood, union_no_overlap

from .plot_sunburst import sunburst
from .util import in_category

logger = logging.getLogger(__name__)
memory = joblib.Memory("./.cache/joblib")


def _read_class_csv(filename) -> List[Tuple[str, str, Optional[str]]]:
    with open(filename) as f:
        classes = []
        for line in f.readlines():
            if line.strip() and not line.startswith("#"):
                re, cat, parent = (line.strip().split(";") + [""])[:3]
                classes.append((re, cat, parent or None))
        return classes


def test_read_class_csv():
    assert _read_class_csv("categories.example.csv")


def _read_class_toml(filename) -> List[Tuple[str, str, Optional[str]]]:
    classes = []
    with open(filename) as f:
        data = toml.load(f)

    def _register_category_object(d, cat_name=None, parent=None):
        """Recursively registers categories"""
        if isinstance(d, str):
            assert cat_name
            classes.append((d, cat_name, parent))
        elif isinstance(d, dict):
            for k in d:
                if k == "$re":
                    # Handle this case last
                    continue
                _register_category_object(d[k], cat_name=k, parent=cat_name)
            if "$re" in d:
                _register_category_object(d["$re"], cat_name=cat_name, parent=parent)
                d.pop("$re")

    _register_category_object(data["categories"])
    return classes


def test_read_class_toml():
    assert _read_class_toml("categories.example.toml")


classes: Optional[List[Tuple[str, str, Optional[str]]]] = None
parent_categories: Optional[Dict[str, str]] = None


def _init_classes(
    filename: str = None, new_classes: List[Tuple[str, str, Optional[str]]] = None
):
    global classes, parent_categories

    if filename and filename.endswith("csv"):
        classes = _read_class_csv(filename)
    elif filename and filename.endswith("toml"):
        classes = _read_class_toml(filename)
    elif new_classes:
        classes = new_classes
    else:
        raise Exception

    assert classes
    parent_categories = {tag: parent for _, tag, parent in classes if parent}


def requires_init_classes(f):
    @wraps(f)
    def g(*args, **kwargs):
        if parent_categories is None:
            raise Exception("Classes not initialized, run _init_classes first.")
        return f(*args, **kwargs)

    return g


@requires_init_classes
def get_parent_categories(cat: str) -> Set[str]:
    assert parent_categories is not None  # checked by decorator

    # Recursive
    if cat in parent_categories:
        cats = {parent_categories[cat]}
        for parent in tuple(cats):
            cats |= get_parent_categories(parent)
        return cats
    return set()


hier_sep = "->"


@requires_init_classes
def build_category_hierarchy(cat: str, app: str = None) -> str:
    assert parent_categories is not None  # checked by decorator

    # Recursive
    s = cat
    if cat in parent_categories:
        parent = parent_categories[cat]
        parents_of_parent = build_category_hierarchy(parent)
        if parents_of_parent:
            s = f"{parents_of_parent} {hier_sep} {s}"
    if app:
        app = app.lstrip("www.").rstrip(".com")
        if app.lower() not in s.lower():
            s = f"{s} {hier_sep} {app}"
    return s


@requires_init_classes
def build_category_path(cat: str) -> List[str]:
    """
    Returns the list of category names from the root to ``cat`` (inclusive).

    Unlike ``build_category_hierarchy`` this never includes an app name and is
    never truncated, so it can be used for exact category membership checks.
    """
    assert parent_categories is not None  # checked by decorator

    path = [cat]
    seen = {cat}
    while path[0] in parent_categories:
        parent = parent_categories[path[0]]
        if parent in seen:
            break  # guard against cyclic category definitions
        seen.add(parent)
        path.insert(0, parent)
    return path


_NEVER_MATCH = "(?!)"
_REGEX_META = frozenset(r".^$*+?{}[]\|()")
# Patterns containing any of these might match '\n', cross line boundaries,
# depend on whole-string \A/\Z, or alter flags; route them to per-string matching.
_UNSAFE_BLOB_RE = re.compile(
    r"\\(?:s|n|r|v|f|W|D|S|A|Z|x|u|U|N|[0-7])|\[\^|\[[^\]]*-[^\]]*\]|\n|\(\?[a-zA-Z-]*[sm]"
)
_INLINE_FLAG_RE = re.compile(r"\(\?[aiLmsux]+\)")


def _split_top_level_alt(pattern: str) -> List[str]:
    """Split a regex pattern on top-level `|` (outside groups and char classes)."""
    parts: List[str] = []
    buf: List[str] = []
    depth = 0
    in_class = False
    escaped = False
    for ch in pattern:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\":
            buf.append(ch)
            escaped = True
            continue
        if in_class:
            buf.append(ch)
            if ch == "]":
                in_class = False
            continue
        if ch == "[":
            in_class = True
            buf.append(ch)
            continue
        if ch == "(":
            depth += 1
            buf.append(ch)
            continue
        if ch == ")":
            depth -= 1
            buf.append(ch)
            continue
        if ch == "|" and depth == 0:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf))
    return parts


def _extract_literals(branch: str) -> Optional[List[str]]:
    """If `branch` matches only a small finite set of exact literals (no regex
    semantics beyond optional escaped punctuation or a single `[Aa]`-style
    two-char class), return those literal strings; otherwise return None."""
    i = 0
    n = len(branch)
    # List of choices at each position; expand only if total combinations <= 4
    prefixes: List[str] = [""]
    while i < n:
        ch = branch[i]
        if ch == "\\":
            if i + 1 >= n:
                return None
            nxt = branch[i + 1]
            if nxt.isalnum():  # \b, \d, \w, \s, \1, etc.
                return None
            prefixes = [p + nxt for p in prefixes]
            i += 2
        elif ch == "[":
            end = branch.find("]", i + 1)
            if end == -1 or end == i + 1:
                return None
            inner = branch[i + 1 : end]
            # Only simple literal char classes (no negation ^, ranges -, escapes \)
            if (
                inner.startswith("^")
                or "-" in inner
                or "\\" in inner
                or len(inner) > 2
                or len(prefixes) * len(inner) > 4
            ):
                return None
            prefixes = [p + c for p in prefixes for c in inner]
            i = end + 1
        elif ch in _REGEX_META:
            return None
        else:
            prefixes = [p + ch for p in prefixes]
            i += 1
    # Reject empty literal (would match every string) or newline (blob separator)
    if not prefixes or any(not p or "\n" in p for p in prefixes):
        return None
    return prefixes


class _CompiledClasses:
    """Precomputed matchers and hierarchy lookups for a ruleset."""

    def __init__(
        self,
        rule_list: List[Tuple[str, str, Optional[str]]],
        parents_map: Dict[str, str],
    ) -> None:
        self.rule_list = rule_list
        self.parents_map = parents_map
        self.cat_order: Dict[str, int] = {
            cat: i for i, (_, cat, _) in enumerate(rule_list)
        }
        self.cat_parents: Dict[str, frozenset] = {}
        self.cat_paths: Dict[str, Tuple[str, ...]] = {}
        self.cat_hier: Dict[str, str] = {}

        # All valid compiled rules (used for rare multi-line strings)
        self.all_rules: List[Tuple[re.Pattern, str, frozenset]] = []
        # Fast-path matchers for single-line strings joined with '\n'
        self.lits_cs: List[Tuple[str, frozenset]] = []
        self.lits_ci: List[Tuple[str, frozenset]] = []
        self.blob_res: List[Tuple[re.Pattern, frozenset]] = []
        self.fallback_res: List[Tuple[re.Pattern, str, frozenset]] = []

        for re_pattern, cat, _ in rule_list:
            if cat not in self.cat_parents:
                parents = frozenset(get_parent_categories(cat))
                self.cat_parents[cat] = parents
                self.cat_paths[cat] = tuple(build_category_path(cat))
                self.cat_hier[cat] = build_category_hierarchy(cat)

            if not re_pattern or re_pattern == _NEVER_MATCH:
                continue

            try:
                full_re = re.compile(re_pattern)
            except Exception:
                logger.warning(f"Failed to compile regex for {cat}: {re_pattern}")
                continue

            cat_with_parents = frozenset((cat,)) | self.cat_parents[cat]
            self.all_rules.append((full_re, cat, cat_with_parents))

            ci = re_pattern.startswith("(?i)")
            body = re_pattern[4:] if ci else re_pattern
            if _INLINE_FLAG_RE.search(body):
                self.fallback_res.append((full_re, cat, cat_with_parents))
                continue

            rems: List[str] = []
            for branch in _split_top_level_alt(body):
                lits = _extract_literals(branch)
                # Case-insensitive literal fast path is only exact on ASCII
                # (Unicode re.IGNORECASE folds e.g. 's' <-> 'ſ' and 'σ' <-> 'ς').
                if lits is not None and (not ci or all(lt.isascii() for lt in lits)):
                    for lt in lits:
                        if ci:
                            self.lits_ci.append((lt.lower(), cat_with_parents))
                        else:
                            self.lits_cs.append((lt, cat_with_parents))
                else:
                    rems.append(branch)

            if rems:
                rem_pat = "|".join(rems)
                if _UNSAFE_BLOB_RE.search(rem_pat):
                    rem_full = ("(?i)" + rem_pat) if ci else rem_pat
                    self.fallback_res.append(
                        (re.compile(rem_full), cat, cat_with_parents)
                    )
                else:
                    flags = re.MULTILINE | (re.IGNORECASE if ci else 0)
                    compiled_rem = re.compile(rem_pat, flags)
                    if compiled_rem.search("\n") is not None:
                        rem_full = ("(?i)" + rem_pat) if ci else rem_pat
                        self.fallback_res.append(
                            (re.compile(rem_full), cat, cat_with_parents)
                        )
                    else:
                        self.blob_res.append((compiled_rem, cat_with_parents))


_compiled_cache: Optional[_CompiledClasses] = None


def _get_compiled_classes() -> _CompiledClasses:
    global _compiled_cache
    assert classes is not None and parent_categories is not None
    if (
        _compiled_cache is None
        or _compiled_cache.rule_list is not classes
        or _compiled_cache.parents_map is not parent_categories
    ):
        _compiled_cache = _CompiledClasses(classes, parent_categories)
    return _compiled_cache


def _build_blob(strings: List[str]) -> Tuple[str, List[int]]:
    offsets = [0] * (len(strings) + 1)
    pos = 0
    for i, s in enumerate(strings):
        offsets[i] = pos
        pos += len(s) + 1
    offsets[len(strings)] = pos
    return "\n".join(strings), offsets


@requires_init_classes
def classify(
    events: List[Event], include_app=False, max_category_depth=3
) -> List[Event]:
    assert classes  # just to quiet typechecker, checked by decorator

    if not events:
        return events

    compiled = _get_compiled_classes()

    # Rules only look at title/app/url, and those repeat heavily (the same window
    # title or app recurs thousands of times), so match each distinct string once
    # and resolve category paths/hierarchies once per distinct (title, app, url).
    keys = {(e.data.get("title"), e.data.get("app"), e.data.get("url")) for e in events}
    unique_strings = {v for k in keys for v in k if isinstance(v, str)}
    # Fast blob path applies to single-line ASCII strings (guaranteed exact for
    # ASCII re.IGNORECASE); strings with '\n' or non-ASCII chars use full rules.
    fast_strings = [
        s
        for s in unique_strings
        if "\n" not in s and (not compiled.lits_ci or s.isascii())
    ]
    direct_strings = [
        s for s in unique_strings if "\n" in s or (compiled.lits_ci and not s.isascii())
    ]

    str_tags: Dict[str, Set[str]] = {}
    if fast_strings:
        sl_tags: List[Set[str]] = [set() for _ in range(len(fast_strings))]
        blob, offsets = _build_blob(fast_strings)
        blob_len = len(blob)

        # 1. Case-sensitive literals via C str.find()
        bfind = blob.find
        for lit, cat_with_parents in compiled.lits_cs:
            p = bfind(lit)
            while p != -1:
                idx = bisect_right(offsets, p) - 1
                sl_tags[idx] |= cat_with_parents
                p = bfind(lit, offsets[idx + 1])

        # 2. Case-insensitive ASCII literals via C str.find() on lowercased blob
        if compiled.lits_ci:
            blob_lower = blob.lower()
            blfind = blob_lower.find
            for lit, cat_with_parents in compiled.lits_ci:
                p = blfind(lit)
                while p != -1:
                    idx = bisect_right(offsets, p) - 1
                    sl_tags[idx] |= cat_with_parents
                    p = blfind(lit, offsets[idx + 1])

        # 3. Single-line regexes scanned in C over the '\n'-joined blob
        for r, cat_with_parents in compiled.blob_res:
            srch = r.search
            m = srch(blob)
            while m is not None:
                idx = bisect_right(offsets, m.start()) - 1
                sl_tags[idx] |= cat_with_parents
                nxt = offsets[idx + 1]
                if nxt >= blob_len:
                    break
                m = srch(blob, nxt)

        str_tags = dict(zip(fast_strings, sl_tags))

        # 4. Regexes that may match '\n' or use \A/\Z run per string
        for r, cat, cat_with_parents in compiled.fallback_res:
            srch = r.search
            for s, tags in str_tags.items():
                if cat not in tags and srch(s) is not None:
                    tags |= cat_with_parents

    # 5. Strings with '\n' or non-ASCII chars (when case-insensitive rules exist)
    #    are matched directly against full regex rules for exact Unicode semantics.
    for s in direct_strings:
        tags: Set[str] = set()
        for r, cat, cat_with_parents in compiled.all_rules:
            if cat not in tags and r.search(s) is not None:
                tags |= cat_with_parents
        str_tags[s] = tags

    cat_order = compiled.cat_order
    cat_paths = compiled.cat_paths
    cat_hier = compiled.cat_hier
    uncat_tags = frozenset(("Uncategorized",))
    uncat_path = ("Uncategorized",)
    uncat_hier = _restrict_category_depth("Uncategorized", max_category_depth)

    # Memoize path/hierarchy resolution by (frozenset(tags), app_if_included)
    resolved_cache: Dict[
        Tuple[frozenset, Optional[str]], Tuple[frozenset, Tuple[str, ...], str]
    ] = {}
    key_result: Dict[tuple, Tuple[frozenset, Tuple[str, ...], str]] = {}

    for key in keys:
        t, a, u = key
        tags = set()
        if isinstance(t, str):
            tags |= str_tags[t]
        if isinstance(a, str):
            tags |= str_tags[a]
        if isinstance(u, str):
            tags |= str_tags[u]

        app = a if include_app else None
        if not tags:
            key_result[key] = (uncat_tags, uncat_path, uncat_hier)
            continue

        tags_frozen = frozenset(tags)
        cache_k = (tags_frozen, app)
        res = resolved_cache.get(cache_k)
        if res is None:
            # Always assign the deepest category.
            # Ties are broken by definition order, the later definition winning
            # (like aw-server's categorize), not by set iteration order which
            # varies between runs.
            best_cat = max(
                sorted(tags_frozen, key=lambda c: (-cat_order.get(c, -1), c)),
                key=lambda c: len(cat_paths.get(c) or build_category_path(c)),
            )
            path = cat_paths.get(best_cat) or tuple(build_category_path(best_cat))
            if app:
                hier = build_category_hierarchy(path[-1], app=app)
            else:
                hier = cat_hier.get(path[-1]) or build_category_hierarchy(path[-1])
            hier = _restrict_category_depth(hier, max_category_depth)
            res = (tags_frozen, path, hier)
            resolved_cache[cache_k] = res
        key_result[key] = res

    for e in events:
        d = e.data
        tags_frozen, path, hier = key_result[
            (d.get("title"), d.get("app"), d.get("url"))
        ]
        d["$tags"] = set(tags_frozen)
        d["$category_path"] = list(path)
        d["$category_hierarchy"] = hier

    return events


def _hostname(url: str) -> str:
    return urlparse(url).netloc


def group_by_url_hostname(events: List[Event]) -> Dict[str, List[Event]]:
    return pydash.group_by(events, lambda e: _hostname(e.data["url"]))


def unfold_hier(s: str) -> List[str]:
    cats = s.split(" -> ")
    cats_s = []
    for i in range(1, len(cats) + 1):
        cats_s.append(" -> ".join(cats[:i]))
    return cats_s


def time_per_category(events: List[Event], unfold=True) -> typing.Counter[str]:
    c: typing.Counter[str] = Counter()
    for e in events:
        if unfold:
            cats = unfold_hier(e.data["$category_hierarchy"])
        else:
            cats = [e.data["$category_hierarchy"]]
        for cat in cats:
            # FIXME: This will be wrong when subcategories with the same name exist with different parents
            c[cat] += e.duration.total_seconds()
    return c


def _plot_category_hierarchy_sunburst(events):
    counter = time_per_category(events, unfold=False)
    data = {}
    for cat in counter:
        cat_levels = cat.split(" -> ")
        level = data
        for c in cat_levels:
            if c not in level:
                level[c] = {"time": 0, "subcats": {}}
            level[c]["time"] += counter[cat]
            level = level[c]["subcats"]

    def dict_hier_to_list_hier(d):
        return sorted(
            [
                (k, v["time"], dict_hier_to_list_hier(v["subcats"]))
                for k, v in d.items()
            ],
            key=lambda t: -t[1],
        )

    data = dict_hier_to_list_hier(data)

    sunburst(data, total=sum(t[1] for t in data))
    plt.subplots_adjust(0, 0, 1, 1)


def _restrict_category_depth(s: str, n: int) -> str:
    return " -> ".join(s.split(" -> ")[:n])


def time_per_app(events):
    c = Counter()
    for e in events:
        if "app" in e.data:
            c[e.data["app"]] += e.duration.total_seconds()
    return c


def query2ify(f) -> str:
    """Decorator that transforms a Python function into query2 strings using inspection"""
    import inspect

    srclines = inspect.getsource(f).split("\n")
    # remove decoration and function definition
    srclines = srclines[2:]
    # remove comments (as query2 doesn't yet support them)
    srclines = [ln.split("#")[0] for ln in srclines]
    # remove indentation
    srclines = [ln.strip() for ln in srclines]
    # remove blank lines
    srclines = [ln for ln in srclines if ln]
    # remove import statements
    srclines = [
        ln for ln in srclines if not (ln.startswith("import") or ln.startswith("from"))
    ]
    # replace `return ...` with `RETURN = ...`
    srclines = [
        ln if "return" not in ln else ln.replace("return", "RETURN = ")
        for ln in srclines
    ]
    return ";\n".join(srclines) + ";"


def build_query(hostname: str):
    query = _query_complete
    query = query.replace('hostname = ""', f'hostname = "{hostname}"')
    return query


# The following function is later turned into a query string through introspection.
# Fancy logic will obviously not work either.
# TODO: This doesn't correctly handle web buckets since they don't have a hostname set
# NOTE: fmt: off is used since query2ify assumes single-line statements
# fmt: off
@query2ify
def _query_complete():  # noqa
    from aw_transform import (query_bucket, find_bucket, filter_keyvals, exclude_keyvals, period_union, concat)

    hostname = ""  # set in preprocessing

    browsernames_chrome = ["Chromium"]  # TODO: Include more browsers
    browsernames_ff = ["Firefox"]  # TODO: Include more browsers

    events = flood(query_bucket(find_bucket("aw-watcher-window", hostname)))
    events_afk = query_bucket(find_bucket("aw-watcher-afk", hostname))  # TODO: Readd flooding for afk-events once a release has been made that includes the flooding-fix

    # Web stuff is commented out since I don't sync them to my sync testing aw-server instance
    #events_web_chrome = flood(query_bucket(find_bucket("aw-watcher-web-chrome")))
    #events_web_ff = flood(query_bucket(find_bucket("aw-watcher-web-firefox")))

    # Combine window events with web events
    #events_browser_chrome = filter_keyvals(events, "app", browsernames_chrome)
    #events_web_chrome = filter_period_intersect(events_web_chrome, events_browser_chrome)

    #events_browser_ff = filter_keyvals(events, "app", browsernames_ff)
    #events_web_ff = filter_period_intersect(events_web_ff, events_browser_ff)

    #events_web = concat(events_web_chrome, events_web_ff)

    # TODO: Browser events should only be excluded when there's a web-event replacing it
    #events = exclude_keyvals(events, "app", browsernames_chrome)
    #events = exclude_keyvals(events, "app", browsernames_ff)
    #events = concat(events, events_web)

    # Filter away all inactive (afk and non-audible) time
    events_notafk = filter_keyvals(events_afk, "status", ["not-afk"])
    #events_audible = filter_keyvals(events_web, "audible", [True])
    #events_active = period_union(events_notafk, events_audible)
    events_active = events_notafk
    events = filter_period_intersect(events, events_active)

    return events
# fmt: on


def _get_events_toggl(since: datetime, filepath: str) -> List[Event]:
    with open(filepath, "r", encoding="utf-8-sig") as f:
        lines = f.readlines()
        rows = [l.strip().split(",") for l in lines]
        header = rows[0]
        rows = rows[1:]
        entries: List[Dict] = [{"data": dict(zip(header, row))} for row in rows]
        for e in entries:
            for s in ["Start", "End"]:
                yyyy, mm, dd = map(int, e["data"].pop(f"{s} date").split("-"))
                HH, MM, SS = map(int, e["data"].pop(f"{s} time").split(":"))
                e["data"][s] = datetime(yyyy, mm, dd, HH, MM, SS).astimezone(
                    pytz.timezone("Europe/Stockholm")
                )
            e["timestamp"] = e["data"].pop("Start")
            e["duration"] = e["data"].pop("End") - e["timestamp"]
            del e["data"]["User"]
            del e["data"]["Email"]
            del e["data"]["Duration"]

            e["data"]["app"] = e["data"]["Project"]
            e["data"]["title"] = e["data"]["Description"]

    events = [Event(**e) for e in entries]
    events = [e for e in events if since.astimezone(timezone.utc) < e.timestamp]
    return events


def _get_events_smartertime(since: datetime, filepath: str = "auto") -> List[Event]:
    # TODO: Use quantifiedme.load.smartertime to generate json file if filepath is smartertime export (.csv)
    # NOTE: deprecated, use methods in quantifiedme instead
    if filepath == "auto":
        from glob import glob

        filepath = sorted(glob("data/private/smartertime_export_*.awbucket.json"))[-1]

    print(f"Loading smartertime data from {filepath}")
    with open(filepath) as f:
        data = json.load(f)
        events = [Event(**e) for e in data["events"]]

    # Filter out events before `since`
    events = [e for e in events if since.astimezone(timezone.utc) < e.timestamp]

    # Filter out no-events and non-phone events
    events = [
        e for e in events if any(s in e.data["activity"] for s in ["phone:", "call:"])
    ]

    # Normalize to window-bucket data schema
    for e in events:
        e.data["app"] = e.data["activity"]
        e.data["title"] = e.data["app"]

    return events


@memory.cache(ignore=["awc"])
def get_events(
    awc: ActivityWatchClient,
    hostname: str,
    since: datetime,
    end: datetime,
    include_smartertime="auto",
    include_toggl=None,
) -> List[Event]:
    query = build_query(hostname)
    logger.debug(f"Query:\n{query}")

    result = awc.query(query, timeperiods=[(since, end)])
    events = [Event(**e) for e in result[0]]

    if include_smartertime:
        events = union_no_overlap(
            events, _get_events_smartertime(since, filepath=include_smartertime)
        )
        events = sorted(events, key=lambda e: e.timestamp)

    if include_toggl:
        events = union_no_overlap(
            events, _get_events_toggl(since, filepath=include_toggl)
        )
        events = sorted(events, key=lambda e: e.timestamp)

    # Filter by time
    events = [
        e
        for e in events
        if since.astimezone(timezone.utc) < e.timestamp
        and e.timestamp + e.duration < end.astimezone(timezone.utc)
    ]
    assert all(since.astimezone(timezone.utc) < e.timestamp for e in events)
    assert all(e.timestamp + e.duration < end.astimezone(timezone.utc) for e in events)

    # Filter out events without data (which sometimes happens for whatever reason)
    events = [e for e in events if e.data]

    for event in events:
        if "app" not in event.data:
            if "url" in event.data:
                event.data["app"] = urlparse(event.data["url"]).netloc
            else:
                print("Unexpected event: ", event)

    events = [e for e in events if e.data]
    return events


def test_hostname():
    assert _hostname("http://activitywatch.net/") == "activitywatch.net"
    assert _hostname("https://github.com/") == "github.com"


def _print_category(events, cat="Uncategorized", n=10):
    print(f"Showing top {n} from category: {cat}")
    events = [
        e for e in sorted(events, key=lambda e: -e.duration) if cat in e.data["$tags"]
    ]
    print(f"Total time: {sum((e.duration for e in events), timedelta(0))}")
    groups = {
        k: (v[0].data, sum((e.duration for e in v), timedelta(0)))
        for k, v in pydash.group_by(
            events, lambda e: e.data.get("title", "unknown")
        ).items()
    }
    for _, (v, duration) in list(sorted(groups.items(), key=lambda g: -g[1][1]))[:n]:
        print(str(duration).split(".")[0], f"{v['title'][:60]} [{v['app']}]")


def _datetime_arg(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%d").astimezone()


def _build_argparse(parser):
    parser.add_argument("--start", type=_datetime_arg)
    parser.add_argument("--end", type=_datetime_arg)

    subparsers = parser.add_subparsers(dest="cmd2")
    subparsers.add_parser("summary")
    subparsers.add_parser("summary_plot").add_argument("--save")
    subparsers.add_parser("apps")
    subparsers.add_parser("cat").add_argument("category")

    cat_plot = subparsers.add_parser("cat_plot")
    cat_plot.add_argument("--save")
    cat_plot.add_argument("category", nargs="+")

    return parser


def pprint_secs_hhmmss(seconds):
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return (
        (f"{int(hours)}h".rjust(4) if hours else "").ljust(5)
        + (f"{int(minutes)}m".rjust(3) if minutes else "").ljust(4)
        + (f"{int(seconds)}s".rjust(3))
    )


def _print_summary(events):
    start = min(e.timestamp for e in events)
    end = max(e.timestamp + e.duration for e in events)
    duration = sum((e.duration for e in events), timedelta(0))
    coverage = duration / (end - start)
    print(f"    Start:  {start}")
    print(f"      End:  {end}")
    print(f"     Span:  {end - start}")
    print(f" Duration:  {duration}")
    print(f" Coverage:  {round(100 * coverage)}%")
    print()


day_offset = timedelta(hours=4)


def _plot_category_daily_trend(events, categories):
    ax = None
    for cat in categories:
        events_cat = [e for e in events if in_category(e, cat)]
        if not events_cat:
            logger.warning(f"No events in category: {cat}")
            continue
        ts = pd.Series(
            [e.duration.total_seconds() / 3600 for e in events_cat],
            index=pd.DatetimeIndex([e.timestamp for e in events_cat]).tz_convert("UTC"),
        )
        ts = ts.resample("1D").apply("sum")
        ax = ts.plot(label=cat, legend=True)
        ax = (
            ts.rolling(7, min_periods=2)
            .mean()
            .plot(label=f"{cat} 7d rolling", legend=True)
        )
        ax = (
            ts.rolling(30, min_periods=2)
            .mean()
            .plot(label=f"{cat} 30d rolling", legend=True)
        )
    if ax is None:
        return
    ax.set_ylabel("Hours")
    plt.xticks(rotation="vertical")
    plt.ylim(0)


def _main(args):
    try:
        _init_classes("categories.toml")
    except FileNotFoundError:
        raise SystemExit(
            "No categories.toml in this directory. Copy categories.example.toml "
            "to categories.toml and edit it to fit you."
        )

    if args.cmd2 in ["summary", "summary_plot", "apps", "cat", "cat_plot"]:
        if not args.end:
            args.end = datetime.now().astimezone()
        if not args.start:
            how_far_back = timedelta(hours=1 * 12)
            args.start = args.end - how_far_back
        awc = ActivityWatchClient("aw-research")
        events = get_events(
            awc,
            awc.client_hostname,
            args.start,
            args.end,
            include_smartertime=None,
        )
        if not events:
            print(f"No events between {args.start} and {args.end}")
            return
        _print_summary(events)

        events = classify(events, include_app=False)
        # pprint([e.data["$tags"] for e in classify(events)])
        if args.cmd2 in ["summary", "apps"]:
            print(f"Total time: {sum((e.duration for e in events), timedelta(0))}")
            if args.cmd2 == "summary":
                time_per = time_per_category(events)
            elif args.cmd2 == "apps":
                time_per = time_per_app(events)
            for c, s in time_per.most_common():
                print(pprint_secs_hhmmss(s) + f"    {c}")
        elif args.cmd2 == "cat":
            _print_category(events, args.category, 30)
        elif args.cmd2 == "cat_plot":
            _plot_category_daily_trend(events, args.category)
            if args.save:
                plt.savefig(args.save, bbox_inches="tight")
            else:
                plt.show()
        elif args.cmd2 == "summary_plot":
            _plot_category_hierarchy_sunburst(events)
            if args.save:
                plt.savefig(args.save, bbox_inches="tight")
            else:
                plt.show()
    else:
        print(f"unknown subcommand to classify: {args.cmd2}")


if __name__ == "__main__":
    _parser = argparse.ArgumentParser(description="")
    _parser = _build_argparse(_parser)
    _main(_parser.parse_args())
