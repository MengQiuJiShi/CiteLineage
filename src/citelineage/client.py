"""桌面、PDF 和 XML 入口共用的 DeepSeek JSON 客户端。"""

import json
from contextvars import ContextVar
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .tasks import check_stop

DEFAULT_MODEL = "deepseek-flash"


def encode(data):
    # 保持全文序列化顺序一致，通读和逐处问答才可以复用相同的提示前缀。
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


class AccountError(RuntimeError):
    """Credentials or balance require user action before another model request."""


account_failure: ContextVar[list[str] | None] = ContextVar("account_failure", default=None)


class InvalidReply(RuntimeError):
    pass


class ChatClient:
    """按次注入密钥，不写入提示词、日志或磁盘缓存。"""

    def __init__(self, key: str, model: str = DEFAULT_MODEL, *, max_tokens=8192, timeout=180):
        self.model = model
        self.usage = []
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.key = key.strip()
        if (
            not self.key
            or not self.key.isascii()
            or not self.key.isprintable()
            or any(c.isspace() for c in self.key)
        ):
            raise ValueError("请输入有效的 DeepSeek API Key。")

    def __call__(self, messages):
        check_stop()
        failed = account_failure.get()
        if failed:
            raise AccountError(failed[0])
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": 0,
            "max_tokens": self.max_tokens,
            "response_format": {"type": "json_object"},
            "thinking": {"type": "disabled"},
        }
        request = Request(
            "https://api.deepseek.com/chat/completions",
            data=encode(body).encode("utf-8"),
            headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                result = json.load(response)
                choice = result["choices"][0]
                self.usage.append(result.get("usage", {}))
            if choice["finish_reason"] != "stop":
                raise RuntimeError("模型回答未完成，请缩小输入范围后重试。")
            reply = json.loads(choice["message"]["content"])
        except HTTPError as error:
            error.close()
            messages = {
                401: "请核对 DeepSeek API Key。",
                402: "DeepSeek 账户余额不足。",
                429: "DeepSeek 请求过于频繁，请稍后重试。",
            }
            if error.code in (401, 402):
                if failed is not None:
                    failed.append(messages[error.code])
                raise AccountError(messages[error.code]) from None
            raise RuntimeError(
                messages.get(error.code, f"DeepSeek 请求失败（HTTP {error.code}）。")
            ) from None
        except OSError:
            raise RuntimeError("无法连接 DeepSeek，请检查网络后重试。") from None
        except (ValueError, KeyError, IndexError, TypeError):
            raise InvalidReply("DeepSeek 返回的内容无法解析，请重试。") from None
        if not isinstance(reply, dict):
            raise ValueError("模型未返回有效的 JSON 对象。")
        return reply
