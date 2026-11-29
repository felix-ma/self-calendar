# 排班截图 → 日历

排班表截图交给 DeepSeek 多模态模型识别，生成 `.ics`，同步到 iCloud 日历，
再由 GitHub Pages 提供预览和订阅。仓库里不放截图、不含姓名，主程序生成只用 Python 标准库。

```
images/*.png ──recognize──> schedule.json ──build──> docs/schedule.ics ──> Pages
                                      └────────────> iCloud（三个彩色日历）
```

## 文件

| 文件 | 作用 |
| --- | --- |
| `paiban.py` | 识别、生成、同步、发布，一个脚本 |
| `schedule.json` | 排班数据：日期、班次、门店 |
| `places.json` | 门店全称和地址，写进日历地点和导航链接（本机配置） |
| `commute.json` | 起点、门店坐标、车程、通勤方式 |
| `docs/schedule.ics` | 生成好的日历文件，Pages 直接提供 |
| `docs/index.html` | 日历预览页，打开时实时读取 `schedule.ics` |
| `images/` | 截图目录，已 gitignore，只留在本机 |
| `test_paiban.py` | 主程序回归测试，`python3 -m unittest test_paiban -v` |
| `.cache/` | 本机缓存（已 gitignore）：识别结果 + iCloud 同步状态，删掉只是下次多识别/多写一遍 |

## 环境与依赖

主程序 `paiban.py` **只用 Python 标准库**（3.10+），系统 `python3` 直接跑即可，
生成、同步、发布都不需要装任何第三方包。

另有两个第三方依赖，都只在特定场合用到：

| 包 | 谁用 | 不装会怎样 |
| --- | --- | --- |
| `PyYAML` | 「从本机凭据文件读取 `DEEPSEEK_API_KEY`」这条辅助命令 | 报 `No module named 'yaml'`；不导出 Key 时 `publish`/`update` 沿用现有 `schedule.json`，照常工作 |
| `shortcutkit` | `shortcut/build_shortcut.py`（生成 iOS 捷径的 plist） | 报 `No module named 'shortcutkit'`；不影响日历主流程 |

运行时 Linux 环境常被重置、系统安装的包会被清空。为此把依赖放进**项目内的虚拟环境**，
声明化、可一键重建，且不污染系统 Python：

| 路径 | 作用 |
| --- | --- |
| `requirements.txt` | 依赖声明 `PyYAML>=6.0`、`shortcutkit>=3.2`（随仓库提交） |
| `.venv/` | 项目内虚拟环境，已 gitignore，**不入库** |

环境重置后重建（项目根目录）：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

用 venv 跑（推荐，取 Key 辅助命令与重新生成快捷指令都依赖它）：

```bash
.venv/bin/python paiban.py status
# 或先激活，之后照常写 python3 / python
source .venv/bin/activate
```

> 主程序本身不依赖 `.venv`：删掉它，系统 `python3 paiban.py` 仍能生成、同步、发布；
> 只有取 Key 辅助命令（缺 PyYAML）和重新生成快捷指令（缺 shortcutkit）需要它，按上面重建即可。

## 日常用法

```bash
python3 paiban.py publish     # 识别 → 生成 → 同步 iCloud → 推送 GitHub
python3 paiban.py status      # 看未结束的班次和仓库状态
```

`publish` 没设 `DEEPSEEK_API_KEY` 时会跳过识别，直接用现有的 `schedule.json`。
没换过图的截图走本地缓存（`.cache/recognize.json`），不重新调模型；
`--no-cache` 强制全部重新识别（识别完照样回写缓存）。
也可以分步执行：

```bash
export DEEPSEEK_API_KEY=sk-...
python3 paiban.py recognize images/*.png -o schedule.json
python3 paiban.py build
python3 paiban.py sync-caldav
```

## 生成规则

- 时段固定在脚本顶部 `SHIFTS`：早班 08:00–15:00、晚班 15:00–22:00、
  白班 08:00–17:00（午休写在事件备注里）
- 休息日不进日历
- 滚动保留 **31 天**（`RETAIN_DAYS`，可用 `PAIBAN_RETAIN_DAYS` 覆盖）：未结束的班次照常写，
  已结束的继续留在 `.ics` 和 iCloud 里，只有结束超过 31 天的旧班次才在下次发布时删掉，
  相当于每月清一次；`--all` 导出全部历史（含窗口外的旧班次）
- 每张截图必须正好 7 天；第一列按周一推断年份，跨年自动进位
- 同一日期出现在多张图里时，后识别的覆盖先识别的

## 同步到 iCloud

iOS 系统日历只能按「日历」上色，不支持单个事件颜色，所以按班次拆成三个：

| 日历 | 颜色 | 班次 |
| --- | --- | --- |
| 排班·早班 | 绿 `#34C759` | 08:00–15:00 |
| 排班·晚班 | 橙 `#FF9500` | 15:00–22:00 |
| 排班·白班 | 粉 `#FF2D55` | 08:00–17:00 |

- 第一次同步自动建日历并设色，之后只增删改事件
- 内容没变的事件直接跳过（远端 ETag 没变 + 本地缓存的正文哈希一致），
  重复同步只写有变化的，反复跑一遍是幂等的
- UID 由「日期 + 班次 + 门店」哈希得到，稳定不变，改班次是原地覆盖
- 只动 `@paiban2ics` 结尾的事件，不碰日历里的其他事件
- iCloud 同一账号内 UID 唯一，同一个事件不要同时写进两个日历
- 三个日历要分别共享；对方通过 iCloud 共享接受后，颜色和每条事件的提醒都会带过去

凭据只放本机：

```bash
mkdir -p ~/.config/paiban
printf 'ICLOUD_USER=你的 Apple ID\nICLOUD_PASS=App 专用密码\n' > ~/.config/paiban/caldav.env
chmod 600 ~/.config/paiban/caldav.env
```

## 订阅还是导入

- **订阅**（`webcal://` 或「从网址添加」）：定期重新拉取，源里删掉的事件会自动消失
- **导入**（下载 `.ics` 再打开）：一次性复制，之后更新不会同步，重导入只会多一份

订阅地址就是 `https://felix-ma.github.io/self-calendar/schedule.ics`，
把 `https://` 换成 `webcal://` 即可；页面上的「订阅」按钮会自动转。

- Android / Google 日历：网页版「其他日历 → 从网址添加」，填上面的地址
- iPhone：订阅的日历只读，系统**不采用事件里的提醒**，也只有一个颜色；
  要在 iPhone 上分色和按通勤提醒，用 iCloud 共享的三个日历，不要用订阅

## 提醒时间

提醒量按通勤时间算，**5 km 内骑电动车，更远打车**：

- 电动车：`km / speed_kmh × 60 + extra_min`（16 km/h，+5 分钟停车）
- 打车：`OSRM 车程 × traffic_factor + extra_min`（1.8 折算高峰，+8 分钟等车）

结果取整到 5 分钟、夹在 `min_alarm` / `max_alarm` 之间，写进该事件的 `VALARM`。
远的班次提醒早、近的提醒晚；这个数就是「预留」，写在事件备注第一行
（`预留：N 分钟`）。`docs/alarms.json` 里每条闹钟的 `at` 已经按这个预留
算好响铃时刻（与 `VALARM` 同刻），iOS 快捷指令直接取用。

**早班 / 白班响三次**（晚班只在出发前响一次）：

| 提醒 | 时刻 | 备注里的行 |
| --- | --- | --- |
| 🌙 明早有班 | 前一天晚上 21:00 | `前一晚：21:00 提醒` |
| ⏰ 起床洗漱 | 出发前 30 分钟（= 上班前 `预留 + 30`） | `起床：HH:MM 洗漱` |
| 🔔 该出发了 | 上班前 `预留` 分钟 | `通勤：…，HH:MM 出发` |

例如早班 08:00、预留 15 分钟：前一天 21:00 先提醒一次，当天 07:15 
起床洗漱，07:45 该出发了。起床间隔是 `paiban.py` 里的 `WAKE_LEAD`（默认 30 分钟），
「前一天晚上」的时刻是 `NIGHT_ALARM`（默认 21:00）、只给 `NIGHT_SHIFTS`
（早班、白班），要改就改顶部常量再 `publish`。
`docs/alarms.json` 里早班/白班条目多一个 `wake` 字段（只作参考），
**时钟闹钟仍然只建 `at` 这一条**，不建两条，快捷指令不用重装。

- 起点、坐标、车程、通勤方式都在 `commute.json`（本机配置）
- 改速度、系数或某家的 `km` / `drive_min`，重新 `publish` 生效
- 某家想固定方式：加 `"mode": "ebike"` 或 `"taxi"`，否则按 5 km 规则自动判断
- `--alarm off` 关闭提醒，`--alarm 30` 统一提前 30 分钟

## iOS 闹钟

日历提醒会响，但手机静音/专注模式下容易错过，所以另配一个快捷指令，在**时钟里**
也建一个同一时刻的闹钟。iOS 没有读写时钟的 API，只能靠「快捷指令」的
Find / Toggle / Add 三个动作，所以文件由 `shortcut/` 生成、签名后随仓库提交：

- 页面按钮下载：<https://felix-ma.github.io/self-calendar/>
- 每天在「自动化」里跑一次（建议 00:05，关掉「运行前询问」）
- 它拉 `docs/alarms.json`，用**运行时的当前时间**挑出下一条 24 小时内的班次，
  同名闹钟已存在就打开、其它「排班…」闹钟关掉、都没有才新建

闹钟名形如 `排班·早班 07:45`，所以反复运行只维护一个闹钟，不会越攒越多。
细节见 `shortcut/README.md`。

## 设计取舍

- **纯标准库**：主程序免装依赖，ICS 折行、VTIMEZONE、CalDAV 都手写；
  PyYAML（取 Key）与 shortcutkit（生成快捷指令）都隔离进 `.venv`（见「环境与依赖」）
- **`.ics` 提交进仓库**：Pages 只提供静态文件；页面每次打开都带时间戳重新拉取，不受缓存影响
- **滚动保留 31 天**：文件里保留「未结束 + 结束不满 31 天」的历史班次，
  手机日历不被历史占满，最近一个月的排班随时可查
- **按日历分色**：iOS 不支持事件级颜色，写 `COLOR` 也不认，只能拆日历
- **提醒写进事件**：共享日历会把 `VALARM` 一起带过去；订阅日历则不会

## 隐私

仓库里只有代码、配置和排班数据，不含姓名；门店与地址只出现在配置 JSON 里，
不写进说明文档；截图只留在本地 `images/`。
