# Browserless

[返回主页](../README.md)

Browserless 用于处理图片验证码、Cloudflare、Turnstile、异地二次验证等需要真实浏览器渲染的站点。普通 HTTP 直连签到不消耗 Browserless 额度。

## 一、哪些站点会用到 Browserless

走浏览器引擎的站点（规则引擎为 `browserless`）：日历式签到、需点击按钮、带人机盾/滑块/图片验证码的站。典型如憨憨、春天、观众、萝莉、慕雪阁、包子、自由农场、高清杜比等。

- 这类站纯 HTTP 打不开交互按钮或过不去人机验证，必须由浏览器引擎执行。
- 其余普通站点优先走 HTTP / 本机 Playwright，不会主动调用远程 Browserless。

## 二、注册免费额度并获取 Token

1. 打开注册入口：<https://browserless.io/signup/email?plan=free>（免信用卡，免费档）。
2. 注册后进入账户后台：<https://browserless.io/account/>，复制 API Token。
3. 免费档限制（以官方为准）：
   - 每月 1000 units（调用浏览器时才扣，HTTP 签到不扣）；
   - 最多 2 个并发浏览器；
   - 单会话最长 2 分钟；
   - 节点：旧金山 / 伦敦 / 阿姆斯特丹。

## 三、在插件里填写

插件设置页「浏览器验证」区块，字段如下：

| 字段 | 说明 |
| --- | --- |
| Browserless 地址 | 保持默认 `https://production-sfo.browserless.io`；也可用 `production-ams` / `production-lon` 节点 |
| Token 1 | 填入账户后台拿到的 Token（必填） |
| Token 2 / 3 / 4（可选） | 多 Token 轮换，额度用尽或鉴权失败时自动切下一个 |
| Browserless 超时（秒） | 默认 100，建议 120–180 |

> 自建/私有部署可填根地址（如 `http://192.168.1.10:3000`），插件自动补全 BQL 端点；自建实例关闭鉴权时 Token 可留空。

## 四、401 鉴权失败排查

浏览器类站报「Browserless 鉴权失败（HTTP 401）」时，按顺序排查：

1. **Token 是否为空**：当前 4 个 Token 字段全空是 401 的最常见原因，先把 Token 1 填上。
2. **Token 是否复制完整**：检查前后空格、漏字符，重新从后台复制一次。
3. **额度是否用尽**：免费档 1000 units/月，用尽后新请求会被拒；到后台查看用量，或换 Token 2/3/4。
4. **地址是否正确**：确认地址可访问、未填成内网不可达地址。
5. **站点风控**：即使浏览器成功打开，Cloudflare / Turnstile / 异地二次验证仍可能不通过，这属于站点风控，插件无法绕过。

## 五、多 Token 轮换

- 插件支持 4 个 Token；当前 Token 返回额度不足或鉴权失败时，自动尝试下一个。
- 成功使用的 Token 会被记住，下一轮优先复用。

## 六、注意事项

- Browserless 回退会把站点 Cookie 发送到配置的 Browserless 服务，请确认该服务地址可信。
- 对出口 IP 敏感的人机验证站点，云端 Browserless 可能触发异地登录；这类站建议自建 Browserless 或走本机 Playwright。
- 能否通过 Cloudflare / Turnstile 最终取决于站点风控和 Browserless 节点，不保证每次都通过。

---

[返回主页](../README.md)
