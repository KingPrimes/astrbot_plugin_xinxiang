"""句子完整性判断：分段消息攒够一句话再决定唤醒或接话资格。"""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from uuid import uuid4

from astrbot.api.message_components import Plain
from astrbot.api.star import StarTools

MODEL_REPOS = {
    "small": "advent259141/astrbot_debouncer_small",
    "normal": "advent259141/astrbot_debouncer_normal",
}
MAX_HOLDS = 200


@dataclass
class Hold:
    """一个正在等待更多片段、已合并到当前为止文本的候选消息。"""

    message: object
    event: object
    epoch: int
    fragments: int = 1
    timer: "asyncio.Task | None" = field(default=None, repr=False)


class SentenceClassifier:
    """ONNX 句子完整性分类器，同步推理，调用方负责丢进线程池。"""

    def __init__(self, model_path: str, tokenizer_path: str):
        import onnxruntime as ort
        from transformers import AutoTokenizer

        self.tokenizer = AutoTokenizer.from_pretrained(tokenizer_path)
        self.session = ort.InferenceSession(model_path)

    def predict(self, text: str) -> float:
        import numpy as np

        inputs = self.tokenizer(
            text, return_tensors="np", padding=True, truncation=True, max_length=64
        )
        outputs = self.session.run(
            output_names=["logits"],
            input_feed={
                "input_ids": inputs["input_ids"],
                "attention_mask": inputs["attention_mask"],
            },
        )
        logits = outputs[0]
        exp_logits = np.exp(logits - np.max(logits))
        probabilities = exp_logits / np.sum(exp_logits, axis=-1, keepdims=True)
        return float(probabilities[0][1])


class Fragments:
    """按心象自己的 (platform, session, subject) 身份键缓冲分段消息。"""

    def __init__(self, runtime):
        self.runtime = runtime
        self.holds: OrderedDict[tuple, Hold] = OrderedDict()
        self.replays: set[str] = set()
        self.classifier = None
        self._load_failed = False
        self._load_lock = asyncio.Lock()

    def consume_replay(self, message_id) -> bool:
        """命中则消费一次标记，用于识别超时强制重放产生的合成消息。"""
        if not message_id or message_id not in self.replays:
            return False
        self.replays.discard(message_id)
        return True

    def count(self, key) -> int:
        hold = self.holds.get(key)
        return hold.fragments if hold else 0

    def absorb(self, key, message):
        """若该 key 正在等待，合并文本后返回新消息；否则返回 None。"""
        hold = self.holds.get(key)
        if hold is None:
            return None
        text = f"{hold.message.text} {message.text}".strip() if message.text else hold.message.text
        return replace(hold.message, text=text, at=message.at, message_id=message.message_id)

    def hold(self, key, message, event, epoch):
        """记录/续期这一条候选消息；配置了超时秒数时重启超时计时。"""
        previous = self.holds.get(key)
        fragments = previous.fragments + 1 if previous else 1
        if previous and previous.timer:
            previous.timer.cancel()
        entry = Hold(message=message, event=event, epoch=epoch, fragments=fragments)
        timeout = self.runtime.options.get("debounce_timeout_seconds", 10)
        if timeout > 0:
            entry.timer = self.runtime._schedule(self._expire(key, entry))
            # 和 routing.py 的占位告警计时器一样登记，terminate() 时能主动取消，
            # 不必等满超时秒数才让插件卸载完成。
            self.runtime.timers.add(entry.timer)
            entry.timer.add_done_callback(self.runtime.timers.discard)
        self.holds[key] = entry
        self.holds.move_to_end(key)
        if len(self.holds) > MAX_HOLDS:
            _, evicted = self.holds.popitem(last=False)
            if evicted.timer:
                evicted.timer.cancel()

    def release(self, key):
        hold = self.holds.pop(key, None)
        if hold and hold.timer:
            hold.timer.cancel()

    async def _expire(self, key, hold):
        try:
            await asyncio.sleep(self.runtime.options.get("debounce_timeout_seconds", 10))
        except asyncio.CancelledError:
            return
        if self.holds.get(key) is not hold:
            return
        self.holds.pop(key, None)
        if not self.runtime.current_generation(hold.message, hold.epoch):
            return
        if self.runtime.active.get((hold.message.platform, hold.message.session)):
            # 该群/会话当前有活跃 run：重放可能被宿主的追问合并误并入无关请求，宁可放弃。
            return
        await self._replay(hold)

    async def _replay(self, hold):
        """用累计文本伪造一条新事件重新提交，保留原消息里的非文本组件。"""
        message = hold.message
        message_id = f"xinxiang-debounce:{uuid4().hex}"
        self.replays.add(message_id)
        try:
            raw = hold.event.message_obj
            components = [
                part for part in hold.event.get_messages() if not isinstance(part, Plain)
            ]
            abm = await StarTools.create_message(
                type=str(raw.type.value),
                self_id=hold.event.get_self_id(),
                session_id=hold.event.session_id,
                sender=raw.sender,
                message=[Plain(message.text), *components],
                message_str=message.text,
                message_id=message_id,
                group_id=hold.event.get_group_id() or "",
            )
            await StarTools.create_event(abm, platform=message.platform, is_wake=True)
        except (AttributeError, ValueError, RuntimeError, OSError) as exc:
            self.replays.discard(message_id)
            self.runtime.logger.warning(
                "Xinxiang debounce replay failed: %s", type(exc).__name__
            )

    async def classify(self, text) -> bool:
        """返回文本是否已说完整；分类器不可用或任何失败都放行，不拦截正常回复。"""
        if not text.strip():
            return True
        if self.classifier is None and not self._load_failed:
            async with self._load_lock:
                if self.classifier is None and not self._load_failed:
                    try:
                        self.classifier = await self._load()
                    except Exception as exc:  # noqa: BLE001 - 可选 ML 依赖，任何失败都应放行而非拦截回复
                        self._load_failed = True
                        self.runtime.logger.warning(
                            "Xinxiang debounce classifier unavailable: %s",
                            type(exc).__name__,
                        )
        if self.classifier is None:
            return True
        try:
            score = await asyncio.to_thread(self.classifier.predict, text)
        except Exception as exc:  # noqa: BLE001 - 同上，推理失败按完整处理
            self.runtime.logger.warning(
                "Xinxiang debounce judgment failed: %s", type(exc).__name__
            )
            return True
        return score >= self.runtime.options.get("debounce_send_threshold", 0.8)

    async def _load(self):
        model_type = self.runtime.options.get("debounce_model_type", "small")
        directory = StarTools.get_data_dir("astrbot_plugin_xinxiang") / "models" / model_type
        model_path = directory / "model.onnx"
        tokenizer_path = directory / "tokenizer"
        if not model_path.exists() or not tokenizer_path.exists():
            await asyncio.to_thread(self._download, model_type, directory)
        return await asyncio.to_thread(
            SentenceClassifier, str(model_path), str(tokenizer_path)
        )

    @staticmethod
    def _download(model_type, directory):
        import shutil

        from modelscope.hub.snapshot_download import snapshot_download

        repo_id = MODEL_REPOS[model_type]
        cache_dir = snapshot_download(repo_id, cache_dir=str(directory / ".cache"))
        directory.mkdir(parents=True, exist_ok=True)
        src_model = f"{cache_dir}/model/model.onnx"
        shutil.copy2(src_model, directory / "model.onnx")
        shutil.copytree(
            f"{cache_dir}/tokenizer", directory / "tokenizer", dirs_exist_ok=True
        )
