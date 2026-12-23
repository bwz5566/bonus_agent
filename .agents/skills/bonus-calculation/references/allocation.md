# 归属和精度

沿用已核对的总额编号作为 basis_id，使用 `bonus_allocate`。分配方案示例由 `bonus_capabilities` 的 allocation_example 提供。每次只加载当前分配依据和必要的上游字段。

- 确认角色比例和角色内人员份额分别作用在哪个金额上。可按组内指标引用不同角色费率。制度要求保留的余额单列 pending，并说明去向。不得自动按人数补齐或调整尾差。
- 每人一行用 rows，多列姓名用 columns。pairs 的 id 可用于区分同名人，name 是显示名称。姓名比例混合文字列用 text_share。文字为空时检查实际姓名数量。只有明确的单人缺比例口径才使用 missing_share=single 和 default_share。多人缺比例且原件未说明时向用户提问。
- after_sum 先按身份累计再舍入，per_record 逐条舍入，none 保留原值。个人阶段还需封顶或另行扣减时，用人员结果作为新的计算表，并单列差额去向。
- 分页读取 records、people 和 rates，核对每组金额和人员累计。复核已归属、待分配和舍入尾差之和。姓名变更或新比例只修分配，保持原 basis_id。若确认扣留或总包本身有误，再单独复核上游版本。
