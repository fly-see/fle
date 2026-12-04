# alerter.py
# 告警模块：Server酱 + 通用 webhook。
import requests
import logging

logger = logging.getLogger("alerter")


class Alerter:
    def __init__(self, cfg):
        self.sendkey = (cfg.get("serverchan_sendkey") or "").strip()
        self.webhook_url = (cfg.get("webhook_url") or "").strip()
        self.timeout = cfg.get("webhook_timeout", 10)

    def send(self, title, text):
        ok = False
        if self.sendkey:
            try:
                url = f"https://sctapi.ftqq.com/{self.sendkey}.send"
                r = requests.post(url, data={"title": title, "desp": text}, timeout=self.timeout)
                if r.status_code == 200:
                    ok = True
                else:
                    logger.warning("Server酱返回 %s: %s", r.status_code, r.text[:200])
            except Exception as e:
                logger.warning("Server酱发送失败: %s", e)

        if self.webhook_url:
            try:
                r = requests.post(
                    self.webhook_url,
                    json={"title": title, "text": text},
                    timeout=self.timeout,
                )
                if r.status_code < 400:
                    ok = True
                else:
                    logger.warning("Webhook返回 %s", r.status_code)
            except Exception as e:
                logger.warning("Webhook发送失败: %s", e)

        if not ok:
            logger.error("所有告警通道均未成功发送: %s", title)
        return ok
