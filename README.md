# instabox-keepalive-pro

让 [InstaBox](https://instabox.sh) 云机器一直醒着的保活工具 —— **首个支持 GitHub Actions 部署的方案**，不需要自己的 VPS / NAS / Cloudflare 账号，白嫖 GitHub 的定时任务帮你续租。

## 为什么保活必须"从外部发起"

InstaBox 免费档的机器闲置 30 分钟会被自动挂起（`fixedAutoSuspendSeconds: 1800`，账号级锁死改不掉）。在机器**里面**跑保活脚本是没用的：机器一挂起，里面的 cron / systemd 全部冻结，谁也叫不醒自己。续租请求必须来自**外部** —— 这正是 GitHub Actions 的用武之地。

## 相比现有项目（fmzh2021 / pingmike2 / ailg666）的改进

| 能力 | 本项目 | 现有项目 |
|---|---|---|
| GitHub Actions 部署（零服务器） | ✅ 原生支持 | ❌ 只有 VPS / Worker / Docker |
| 8 小时强制上限 | ✅ 到点前主动 suspend→resume，**无冷却**重置计时（停机约 10 秒） | ❌ 只会干等 409 冷却（首次 5-20 分钟，连续触顶最长 2 小时+） |
| 防止 GitHub 60 天不活跃停用定时任务 | ✅ 自动保号提交 | ❌ |
| cron 延迟容错 | ✅ 任务内自循环 50 分钟 + 15 分钟 TTL 租约，双层兜底 | — |
| 多账号 / 409 自愈 / 时间窗 | ✅ 全部支持 | 部分支持 |

## 快速开始（3 步）

### 第 1 步：拿 InstaBox API Key

1. 打开 [instabox.sh](https://instabox.sh)，用 GitHub / Google 登录进控制台
2. 右上角账号菜单 → **Profile → API keys** → **Create Key**
3. 权限选 **Restricted**，勾 `machines:write`（已含 read，够用）
4. **立刻复制**：key 只显示一次，丢了只能重建

### 第 2 步：配置 Secret

把 key 存到 GitHub 仓库的 **Settings → Secrets and variables → Actions → New repository secret**：

| Name | Secret | 说明 |
|---|---|---|
| `INSTABOX_API_KEY` | `ibk_...` | 必填。多账号直接逗号分隔：`ibk_aaa,ibk_bbb` |
| `INSTABOX_API_KEY_2` / `_3` | `ibk_...` | 可选，多账号的另一种写法 |

可选配置（Settings → Secrets and variables → Actions → **Variables** 标签）：

| Name | 默认 | 说明 |
|---|---|---|
| `INSTABOX_MACHINE` | 空=全部 | 只保某台：填机器名或 `m_...` id，多台逗号分隔 |
| `INSTABOX_LEASE_TTL` | `900` | 租约时长（秒），30-3600 |
| `INSTABOX_RENEW_EVERY` | `600` | 续租间隔（秒），必须小于 TTL |
| `INSTABOX_ROTATE_BEFORE_MIN` | `20` | 剩余运行额度少于此分钟数时自动轮换 |
| `INSTABOX_KEEP_WINDOW` | 空=全天 | 北京时间保活窗口，如 `9-23`；窗口外自动释放租约让机器休眠并清零冷却计数 |

### 第 3 步：启用 Actions

仓库 → **Actions** 标签页 → 选中 `instabox-keepalive` → **Enable workflow**。之后每小时自动跑一轮；也可以手动点 **Run workflow** 测试。

想立刻验证：Run workflow 时把 mode 填 `status` 看机器状态，填 `once` 跑一轮续租。

## 它是怎么工作的

```
GitHub Actions (每小时) ──┐
                          │  自循环 50 分钟，每 10 分钟：
                          ▼
        PUT /v1/machines/{id}/activity-leases/keepalive   ← 官方活跃租约
                          │
        409 machine_not_running? ──→ POST /resume (或 /start) ──→ 重试续租
                          │
        剩余额度 < 20 分钟?  ──→ POST /suspend → POST /resume
                                （手动暂停无冷却，重置 8 小时计时）
```

- **30 分钟闲置休眠**：靠官方 Activity Lease 租约挡住
- **8 小时强制上限**：靠主动轮换挡住（普通项目触顶后进阶梯冷却：5-20 分钟 → 60-75 分钟 → 120-135 分钟；本项目基本不会触顶）

## 本地 / VPS 上也能跑（可选）

同一个脚本不依赖 GitHub，装在任何常开机器上用 cron 跑：

```bash
export INSTABOX_API_KEY=ibk_xxx
python3 keepalive.py once      # 续租一轮
python3 keepalive.py status    # 看机器状态 / 剩余额度 / 冷却时间
python3 keepalive.py release   # 释放租约，恢复自然休眠
python3 keepalive.py loop 50   # 自循环 50 分钟
```

crontab 示例（只在工作时间保活）：

```cron
*/10 1-14 * * * INSTABOX_API_KEY=ibk_xxx python3 /path/to/keepalive.py once
```

## 注意事项

- **只用于你自己账号下的机器**；key 只放 GitHub Secret，不要写进代码或日志
- `INSTABOX_KEEP_WINDOW` 推荐设置：24 小时连轴转没必要，且万一轮换失败连续触顶会触发越来越长的阶梯冷却；夜间让它自然休眠反而更稳
- 公开仓库的定时工作流在 60 天无提交后会被 GitHub 停用 —— 本项目的 workflow 已内置自动保号提交，无需操心
- 免费档另有每月 100 GiB 出网流量限制，保活请求流量可忽略不计

## 致谢与参考

- [fmzh2021/instabox-keepalive](https://github.com/fmzh2021/instabox-keepalive) / [pingmike2/instabox-keepalive](https://github.com/pingmike2/instabox-keepalive) —— VPS/Worker/Docker 版思路来源
- [InstaBox 官方文档](https://instabox.sh/docs/machines/auto-pause) —— Activity Lease API 与冷却规则

## 免责声明

本项目调用的是 InstaBox 官方 API（activity lease / resume / suspend），仅供管理你自己账号下的机器。平台规则可能变化，使用产生的一切后果由使用者自行承担。

## License

MIT
