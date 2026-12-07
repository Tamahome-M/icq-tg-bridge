"""Короткая диагностика валидации ответа MAX для журнала и консольного входа."""

def _path_names(model_title: str):
    from pydantic import BaseModel
    from pymax.types import domain

    cls = getattr(domain, model_title, None)
    schema = cls.model_json_schema() if isinstance(cls, type) and issubclass(cls, BaseModel) else {}
    # В loc Pydantic кладёт как имена полей, так и ключи словарей из ответа.
    # Печатаем только названия из схемы библиотеки и позиции в массивах.
    models = schema.get("$defs", {})
    names = set(models)
    arrays = set()
    mappings = set()
    for model in (schema, *models.values()):
        for name, field in model.get("properties", {}).items():
            names.add(name)
            if isinstance(field.get("const"), str):
                names.add(field["const"])
            options = (field, *field.get("anyOf", []))
            if any(option.get("type") == "array" for option in options):
                arrays.add(name)
            if any("additionalProperties" in option for option in options):
                mappings.add(name)
    return names, arrays, mappings


def _validation_summary(exc) -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        release = version("maxapi-python")
    except PackageNotFoundError:
        release = "?"
    count = exc.error_count()
    names, arrays, mappings = _path_names(exc.title)
    details = []
    for error in exc.errors(include_input=False, include_context=False, include_url=False)[:3]:
        path = ""
        prev = None
        for part in error["loc"]:
            if isinstance(part, str) and part.startswith(("tagged-union[", "dict[", "list[")):
                continue
            if prev in mappings:
                path += "[*]"
                prev = None
                continue
            if isinstance(part, int) and prev in arrays:
                path += f"[{part}]"
            elif part in names:
                path += ("." if path else "") + part
            else:
                path += "[*]"
            prev = part
        if len(path) > 88:
            path = "…" + path[-87:]
        details.append(f"{path or '<корень>'} ({error['type']})")
    if count > len(details):
        details.append(f"ещё {count - len(details)}")
    return f"PyMax {release}, {exc.title}, ошибок {count} — " + ", ".join(details)


async def connect_with_diagnostics(connect) -> None:
    # MAX опционален. Pydantic уже загружен самим PyMax при создании клиента.
    from pydantic import ValidationError

    try:
        await connect()
    except ValidationError as exc:
        raise RuntimeError(_validation_summary(exc)) from None
