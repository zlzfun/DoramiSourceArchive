// Editable starting points only. Selection never writes preferences or verdicts.
export const CUSTOM_INTEREST_EXAMPLES = Object.freeze([
  { id: 'coding', name: '编程智能体', requirement: '关注编程智能体在真实代码库中定位问题、修改代码、运行测试与代码审查的工程实践。排除只有排行榜或宣传、没有具体开发过程的文章。' },
  { id: 'rsi', name: 'RSI 自进化', requirement: '关注智能体通过失败轨迹、自动生成任务、训练与评估闭环改进自身能力的研究和实践。需要说明迭代机制与防退化验证，排除普通提示词优化和单次模型升级宣传。' },
  { id: 'proactive', name: '主动性 Agent', requirement: '关注智能体主动发现任务、持续观察环境、规划行动和主动协作的设计。需要涉及触发机制、长期任务或干预边界，排除仅响应用户单轮请求的聊天工具。' },
  { id: 'games', name: 'AI 游戏开发', requirement: '关注 AI 在游戏开发中的代码、美术、关卡、NPC 行为和测试工作流，包含具体制作过程或可复用技术。排除只玩游戏的智能体评测与游戏行业融资新闻。' },
  { id: 'enterprise', name: '企业内网 Agent', requirement: '关注企业内网智能体的部署、权限、审计和真实工程实践。需要原文说明系统集成或实施过程，排除纯融资宣传、采购猜测与顺带提及。' },
  { id: '3d', name: 'AI 3D 建模', requirement: '关注用 AI 生成或编辑三维网格、几何、纹理和可用三维资产的技术与制作流程，包括拓扑、面数与材质质量。排除仅用 AI 建立科学预测模型、分子性质预测或数值仿真的文章。' },
  { id: 'science', name: 'AI 科学建模', requirement: '关注用 AI 建立物理、化学、生物或材料科学的预测模型与仿真方法，需有训练、验证或实验依据。排除三维美术资产、游戏道具网格和纹理生成。' },
]);
