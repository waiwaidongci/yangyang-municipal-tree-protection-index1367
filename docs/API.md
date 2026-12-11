# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 界桩核证与测费动作

| 动作 | 用途 |
| --- | --- |
| `register-survey-crews` | 登记一张单上至多八支测队的名册（整体替换）。 |
| `register-boundary-stakes` | 登记至多十二根桩的坐标、测费和所需独立测队数。 |
| `read-survey-crew-roster` / `read-boundary-stakes` | 回读当前名册与桩册。 |
| `check-stake-witness-coverage` | 按工区、日期核证每根桩由哪些测队作证；同队多批图合并为一个来源。 |
| `preview-survey-fee-order` | 返回每个现钱总额对应的最小保证额、备付和分钱安排，支持 `cash_total`、`guarantee_cap`、`minimums` 诉求。 |
| `open-survey-fee-order` | 按预览结论开单，固化现钱、备付、保证额和当日资格。 |
| `read-survey-fee-order` | 回读单据、前沿、资格和全部合领记录。 |
| `settle-fee-claim` | 够格组队合领一根桩并支取备付；可重放，需带 Idempotency-Key。 |
| `read-fee-claim-receipt` | 按领款号查队员、桩、补款、当时现钱和约定保证额。 |
| `correct-survey-fee-order` | 按更正后的图纸重算资格；备付不足时返回需添金额与互斥领款组队。 |

`settle-fee-claim` 是唯一登记在重放集合中的新动作，重复 Idempotency-Key 且输入一致时返回原回执，
不重复扣款；同号不同输入返回 409。
