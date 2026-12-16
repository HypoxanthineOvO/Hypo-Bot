from .inventory import load_inventory
from .health import module_health, shared_module_health
from .readonly import read_console
from .implementation import implementation


def architecture(ctx, shared=()):
    response = load_inventory(ctx)
    names = {module.id: module.name for module in response.modules}
    health = {item.id: item for item in shared}
    missing = {id: name for id, name in names.items() if id not in health}
    if missing:
        health.update((item.id, item) for item in module_health(ctx, missing))
    for module in response.modules:
        module.health = health[module.id].model_copy(update={"name": module.name})
        module.impl, module.impl_detail = implementation(ctx, module)
    return response


async def architecture_response(ctx):
    modules, _ = await shared_module_health(ctx)
    return await read_console(ctx, architecture, modules)
