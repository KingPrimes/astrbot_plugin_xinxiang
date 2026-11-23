"""读取宿主已加载模型的元数据，配置视图不接触密钥与接口设置。"""

from astrbot.api.provider import ProviderType


def model_options(context, kind):
    """普通模型走 Context 公共接口；决策实例从宿主决策服务的管理器读取。"""
    empty = "使用 AstrBot 默认决策模型" if kind == "decision" else "请选择聊天模型"
    options = [{"value": "", "label": empty}]
    if kind == "decision":
        manager = getattr(getattr(context, "decision", None), "provider_manager", None)
        providers = getattr(manager, "decision_provider_insts", ())
        expected = ProviderType.DECISION
    else:
        getter = getattr(context, "get_all_providers", None)
        providers = getter() if callable(getter) else ()
        expected = ProviderType.CHAT_COMPLETION
    for provider in providers:
        meta = provider.meta()
        if meta.provider_type == expected and meta.id:
            options.append(
                {"value": meta.id, "label": f"{meta.id} · {meta.model or meta.type}"}
            )
    return [options[0], *sorted(options[1:], key=lambda item: item["value"])]
