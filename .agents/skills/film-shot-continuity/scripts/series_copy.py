"""Expand one drama's production copy. Pass only text fields, never source evidence or asset IDs."""
import argparse
import json
from pathlib import Path
import re
import sys
import unicodedata


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"重复键 {key}，不能覆盖已有文案")
        result[key] = value
    return result


def pair(value, where):
    if not isinstance(value, list) or len(value) != 2 or not all(
        isinstance(v, str) and v.strip() for v in value
    ):
        raise ValueError(f"{where} 需要 [来源, 本剧用词]")
    return value


def normalized(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


class CopyBook:
    @classmethod
    def load(cls, path):
        path = Path(path)
        data = json.loads(path.read_text("utf-8-sig"), object_pairs_hook=unique)
        if path.name != "全剧文案.json" and path.stem != data["作品ID"]:
            raise ValueError("文件名与作品 ID 不符")
        return cls(data)

    def __init__(self, data):
        self.data = data
        if not all(data[k] for k in ("作品ID", "来源", "范围")) or type(data["版本"]) is not int or data["版本"] < 1:
            raise ValueError("请填写作品 ID、来源、范围和正整数版本")
        entries = data["条目"]
        if [k for k, v in entries.items() if v["类别"] == "剧名"] != ["T"]:
            raise ValueError("每部作品应有且仅有一个剧名 T")
        self.names, options, owners = {}, {}, {}
        for key, row in entries.items():
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", key) or not row["首见"]:
                raise ValueError(f"{key} 的编号或首见依据有误")
            main = [row["原名"], row["定名"]]
            variants = {key: main}
            for label, value in row.get("变体", {}).items():
                if not re.fullmatch(r"[\w-]+", label):
                    raise ValueError(f"{key} 变体名无效")
                variants[key + "." + label] = value
            for ref, value in variants.items():
                old, new = pair(value, ref)
                if normalized(old) == normalized(new) and not row.get("保留依据"):
                    raise ValueError(f"{ref} 未改名。如有明确要求，请填写保留依据")
                if any(part in new for part in ("{{", "}}")):
                    raise ValueError(f"{ref} 的定名必须是实词")
                self.names[ref] = new
                # Single characters and context-specific forms require an explicit ID.
                if len(old.strip()) > 1:
                    options.setdefault(old, set()).add(new)
                    if ref in row.get("按身份引用", []):
                        options[old].add(None)
            owner = owners.setdefault((row["类别"], normalized(row["定名"])), key)
            if owner != key and not row.get("同名依据"):
                raise ValueError(f"{owner} 和 {key} 重名，需要区分角色或注明同名依据")
        self.options = options
        words = sorted(set(options) | set(self.names.values()), key=len, reverse=True)
        self.pattern = re.compile(r"\{\{([^{}]+)\}\}|" + "|".join(map(re.escape, words)))
        targets = {normalized(n) for n in self.names.values()}
        self.legacy = {normalized(n): n for n in options if normalized(n) not in targets}
        self.scan = re.compile("|".join(map(re.escape, sorted(targets | self.legacy.keys(), key=len, reverse=True))))
        for key in data["分镜"]:
            if not re.fullmatch(r"E\d{3,}-S\d{3,}", key):
                raise ValueError(f"镜号格式错误 {key}，应如 E001-S023")
            self.shot(key)

    def check(self, text):
        if "{{" in text or "}}" in text:
            raise ValueError("仍有未展开的文案引用")
        found = {self.legacy[w] for w in self.scan.findall(normalized(text)) if w in self.legacy}
        if found:
            raise ValueError("仍有原称 " + "、".join(sorted(found)))
        return text

    def render(self, text):
        """One non-recursive pass. Use {{ID.form}} for ambiguous names."""
        def resolve(match):
            ref, word = match[1], match[0]
            if ref is not None:
                if ref not in self.names:
                    raise ValueError(f"未登记的引用 {ref}")
                return self.names[ref]
            if word not in self.options:
                return word
            values = self.options[word]
            if len(values) != 1 or (word in self.names.values() and word not in values):
                raise ValueError(f"称呼 {word} 有歧义，请按身份或时段指定引用")
            return next(iter(values))
        return self.check(self.pattern.sub(resolve, text))

    def shot(self, key):
        """Return only the target strings, in source order, keeping dialogue separate from graphics."""
        cue = self.data["分镜"][key]
        result = {}
        for field in ("口播", "画面"):
            rows = cue.get(field, [])
            result[field] = [self.render(pair(row, key + field)[1]) for row in rows]
        for field in ("说话人", "落版", "承接"):
            if field in cue:
                result[field] = self.render(cue[field])
        return result

    def dialogue(self, key, source_lines):
        """Bind an ordered list of utterances from one shot without silently skipping a speaker."""
        rows = self.data["分镜"][key].get("口播", [])
        if list(source_lines) != [old for old, _ in rows]:
            raise ValueError(f"{key} 的口播与来源不符，核对镜号、说话人和断句")
        return self.shot(key)["口播"]


def main():
    parser = argparse.ArgumentParser(description="读取并检查全剧文案，输出本剧版制作字段")
    parser.add_argument("book", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--shot", help="按镜号输出制作文案，例如 E001-S023")
    mode.add_argument("--text", help="展开一段已改写的制作文字中的名称和引用")
    mode.add_argument("--check", type=Path, help="查纯制作文本的旧称与未解析引用")
    args = parser.parse_args()
    try:
        book = CopyBook.load(args.book)
        if args.shot:
            print(json.dumps(book.shot(args.shot), ensure_ascii=False, indent=2))
        elif args.text is not None:
            print(book.render(args.text))
        else:
            if args.check:
                book.check(args.check.read_text("utf-8-sig"))
            print(f"《{book.names['T']}》 v{book.data['版本']} · {len(book.data['条目'])} 条 · {len(book.data['分镜'])} 镜，已通过文案检查")
    except (ValueError, KeyError, OSError, TypeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
