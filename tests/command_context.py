import inspect
from functools import wraps
from types import SimpleNamespace


def completion(command, context, value="", *, option=None):
    focused = next(o for o in command.options if option is None or o.name == option)
    data = {"name": command.name, "options": [
        {"name": focused.name, "type": focused.input_type.value, "value": value or "", "focused": True}
    ]}
    interaction = SimpleNamespace(user=context.author, guild_id=context.guild_id, data=data)
    return SimpleNamespace(command=command, interaction=interaction, focused=focused, value=value)


def bind(context, command, *args, **kwargs):
    values = inspect.signature(command.callback).bind(context, *args, **kwargs).arguments
    options = {option.name: option.input_type.value for option in command.options}
    context.command = command
    interaction = getattr(context, "interaction", None)
    if interaction is None:
        interaction = context.interaction = SimpleNamespace()
    interaction.data = {"name": command.name, "options": [
        {"name": name, "type": options[name], "value": value.id if hasattr(value, "id") else value}
        for name, value in values.items() if name in options
    ]}
    return context


def prepare(command):
    callback = command.callback
    if callback.__dict__.get("test_bound_context"):
        return command

    @wraps(callback)
    async def invoke(context, *args, **kwargs):
        bind(context, command, *args, **kwargs)
        return await callback(context, *args, **kwargs)

    invoke.__dict__["test_bound_context"] = True
    command.callback = invoke
    return command
