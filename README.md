# hivepress · 蜂场摇蜜封桶定级台

## 所属领域 / 子方向

- **所属领域**：其它垂类
- **子方向**：蜂业 · 摇蜜封桶与蜜样定级（非窑炉烧成、非缆绳捻制、非矿样化验、非电力出清、非铸造合模、非种业田间、非永续量化）

## 产品一句话

蜂群群势锁定 → 摇蜜作业场次 → **蜜桶封存** → 折光/湿度采样 → **桶批结存** → 蜜样定级出证 → 冷库落位 → **出库扣桶余量**。

关键不变量：

1. 群势未锁定，禁止开摇蜜场次。
2. 场次未结场，禁止正式封桶。
3. 正式定级证必须绑定已封存桶批。
4. 出库扣余量必须绑定合格正式定级证。
5. 外置折光仪 / 蜂箱湿度计为空桩；未接通禁止用缓存顶替实测。

## 与邻仓主骨正交

| 邻仓 | 主骨 | 本仓差异 |
| --- | --- | --- |
| kilnfire | 窑次曲线封存 → 出窑检选 | 本仓无窑温曲线，是摇蜜场次 / 封桶 / 定级 |
| ropeyard | 捻制结批 → 破断检 → 裁切 | 本仓无捻度卷盘，是蜂群 / 蜜桶 / 冷库扣余 |
| oreassay | 封样 → 品位证 | 本仓是蜂业蜜桶，不是矿样交割 |
| gridclear | 出清快照 → 结算电量 | 本仓无电力申报 |

## H3 写路径备择（出题用）

1. **封桶**：把场次结场核验与正式封桶戳捆同一事务；或先落影子封桶匣，结场后原子升正。  
2. **定级出证**：未封存桶批整笔拒写正式证；或影子定级证待封存后原子迁入。  
3. **群势锁定**：锁定后禁改群势分与继箱组成；未锁禁开场次。

正确性口径只能走甲乙中的一种且两边不得混用。

## hivepress-03 锁册：钉死甲写法（未封存禁正式出证）

题号 `hivepress-03`（细项：蜂业·摇蜜封桶定级）本轮锁定**甲写法**，不与乙路混用：

- **落库事务**：`backend/grade_flow.py` 正式出证在 `store.write_transaction()`（`BEGIN IMMEDIATE`）内重新读取桶批并复核封存戳（`sealed=1` 且 `seal_token` 非空），校验与 `grade_tickets` 落表同一事务；缺封戳即回滚/空提交并写 `grade.deny_seal` 审计，正式定级区保持零新增行。影子证（显式 `as_shadow=true`）是独立可选通道，升正同样过该事务闸。
- **令牌互斥**：封存写口（`drum_flow.seal_fill`）与定级出证/升正共用 `backend/mutex.py` 的 `seal:grade:fill:{fill_id}` 令牌；`guarded()` 以进程内按名锁 + DB 互斥行串行，同名活令牌对同一演员也判 409 并记 `lost` 痕迹。
- **账实同屏**：`/api/grades` 每行带 `fill_sealed / fill_seal_token / fill_sealed_at / seal_aligned / misaligned`；定级页证号与封存戳同行渲染，错位正式证红标 `row-misaligned`，未封存选中时出证红闸且按钮禁用；总览/冷库页同步剔除错位证。
- **验收册**：`pytest tests/hp_f03_need_seal.py tests/hp_f03_mirage_grade.py tests/hp_f03_race_grade.py`（16 项）；并发双请求脚本 `scripts/race_hp_f03_grade`（自起临时服务或 `HP_RACE_BASE_URL` 压测活服务）。

## 技术栈

- FastAPI + SQLite + Vue 3（CDN）全中文 UI
- 单服务：`docker compose up -d --build`
- 开发：`uvicorn app:app --reload --port 13040` + `pytest`
- 库文件环境变量：`HIVEPRESS_DB`

## 一键起

```bash
docker compose up -d --build
# http://localhost:13040
# 账号 keeper / hive-demo
```
