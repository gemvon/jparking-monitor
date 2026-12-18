# jparking-cloud

捷停车在停状态云端监控（GitHub Actions 版，免费、24 小时在线）。

每 15 分钟查一次车牌状态，与上次比对，**入场/出场** 时通过 Bark 推送 iPhone。

## 需要的 Secrets

| Secret | 内容 |
|---|---|
| `JP_TOKEN` | 捷停车 sytToken（微信小程序里读出的那份） |
| `JP_CARS` | 车牌列表，逗号分隔，如 `粤-AW56Q5` |
| `BARK_URL` | Bark 推送地址，如 `https://api.day.app/XXXXXXXX`（Bark App 首页复制） |

## 行为

- 北京时间 0~6 点降频为每小时一次（省请求、避风控）
- `123012`（风控）→ 冷却 45 分钟并 Bark 提醒
- `6002`（token 失效）→ 冷却 6 小时并 Bark 提醒
- token 剩余 < 3 天 → 每天 Bark 提醒一次
- `state.json` 里车牌用 sha1 前 12 位做 key，不存明文；仓库可公开
- 每天至少一次心跳 commit，避免 GitHub 60 天无活动停用 schedule

## 手动触发

Actions 页面 → jparking-monitor → Run workflow。
