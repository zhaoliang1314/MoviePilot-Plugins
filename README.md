# MoviePilot 插件库（自用 / 分享）

本仓库提供两个自建 MoviePilot 插件，采用 MP 标准插件市场结构（根目录 `package.json` + `plugins/<插件id>/`），可直接作为第三方插件库地址添加到 MoviePilot。

## 添加方式

1. 把本仓库上传到你自己的 GitHub 账号（仓库名建议 `MoviePilot-Plugins`，Public）。
2. 在 MoviePilot 里打开：**设置 → 插件 → 插件市场仓库地址**（多仓库用英文逗号分隔），填入：

```
https://github.com/<你的GitHub用户名>/MoviePilot-Plugins
```

3. 保存后到 **设置 → 插件 → 安装插件** 搜索插件名，即可安装。

> 注意：MP 只接受 `github.com` 域名形式的仓库地址；本地目录不走这一套，本地仓用 `PLUGIN_LOCAL_REPO_PATHS`。
> 若安装时报 GitHub API 限流（`contents` 接口匿名每小时 60 次），在 MP 里配置 `GITHUB_TOKEN`，或在该仓库为每个版本发布 GitHub Release（资产名形如 `v1.1.1.zip`，zip 根目录即插件文件），MP 会优先走 Release 下载。

## 插件列表

| 插件 ID | 名称 | 版本 | 说明 |
| --- | --- | --- | --- |
| `PtSeedGroup` | 站点保种组 | 1.1.1 | 复用 MP 已添加站点的 Cookie 搜索种子，按文件清单指纹比对本地已完成种子，命中后注入 transmission 一起做种；通知只报搜索/命中/成功/失败次数与各站点在各下载器的成功数 |
| `PtAllSignIn` | PT全站签到 | 1.1.0 | 遍历 MP 已添加的全部 PT 站点自动签到，并对全站做登录态校验与展示；记录成功/已签/失败原因 |

## 使用前提

- `PtSeedGroup`：需要 MP 里已登录的站点（Cookie 有效）、至少一个 transmission 下载器、本地已有对应文件；不依赖站点 API / pieces-hash。
- `PtAllSignIn`：复用 MP 站点 Cookie / 账号；滑块类站点需要本机 Playwright 或配置 Browserless Token；馒头仅支持登录保活。

## 目录结构

```
package.json                  # 插件索引（版本、描述、更新历史）
plugins/ptseedgroup/          # 站点保种组
plugins/ptallsignin/          # PT全站签到（含 sites/ 站点适配、docs/ 文档）
```

## 更新维护

1. 修改 `plugins/<插件id>/` 下的代码；
2. 同步更新 `package.json` 里对应插件的 `version` 和 `history`；
3. 同步更新插件类里的 `plugin_version` 常量（MP 显示与升级判定用它）；
4. 提交推送；MP 端在插件市场里刷新即可看到新版本。

## 免责声明

自用插件，按现状提供，不保证适配所有站点与 MP 版本；使用前请自行评估对账号与站点的风险。
