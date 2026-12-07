"""Literal relative-path exclusions shared by delivery and source checks."""


def normalize_exclusions(paths: list[str] | None) -> list[str]:
    result = []
    for path in paths or []:
        value = path.rstrip("/")
        if not value or "\\" in value or any(part in {"", ".", ".."} for part in value.split("/")):
            raise ValueError("排除项须为清单中的相对路径，不能包含空层级、. 或 ..")
        if value not in result:
            result.append(value)
    return result


def is_excluded(path: str, exclusions: list[str]) -> bool:
    return any(path == parent or path.startswith(parent + "/") for parent in exclusions)
