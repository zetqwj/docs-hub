"""Entirely synthetic corpus and simulated nearest neighbors."""
DOCS, SEMANTIC = "docs_search", "semantic_search"
PAGES = {
    "lunar": "# 달 관측\n## 월식\n달이 지구의 그림자로 들어간다.",
    "garden": "# Gardening\nGrow violet flowers in pots.",
    "camera": "# Camera\nTripod and lens calibration. Lens error E427.",
    "legacy/old": "# Camera\nE427 garden 월식",
}
BLOCKED = "clients/corp-isolated-a/hidden.md"
NEIGHBORS = {"shadow on the moon": ["lunar", "camera"], "planter": ["garden", "lunar"]}
CASES = [
    (DOCS, "월식", "lunar"), (DOCS, "E427", "camera"), (DOCS, "violet", "garden"),
    (SEMANTIC, "shadow on the moon", "lunar"), (SEMANTIC, "planter", "garden"),
    (SEMANTIC, "calibration", "camera"),
]
