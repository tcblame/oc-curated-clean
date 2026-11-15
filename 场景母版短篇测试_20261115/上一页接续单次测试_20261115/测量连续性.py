"""只读取原图做有限位置对照，不生成、裁切或改写任何图片。"""
from pathlib import Path
import json
from PIL import Image, ImageChops, ImageStat

ROOT = Path(__file__).resolve().parent
BASELINE = json.loads((ROOT / "对照基准.json").read_text())
RESULT = ROOT / "模型原图/第03页_v003_上一页接续原图.png"


def counter_edges(image):
    edges = []
    for lo, hi in ((2, 24), (1062, 1084)):
        v = {
            y: sum(sum(image.getpixel((x, y))) / 3 for x in range(lo, hi)) / (hi - lo)
            for y in range(1000, 1240)
        }
        candidates = [y for y in range(1040, 1200) if v[y] - v[y - 1] > 20]
        if not candidates:
            raise ValueError("柜台边条无可识别过渡，停止而不是伪造坐标")
        best = max(candidates, key=lambda y: sum(v[y + k] for k in range(2, 13))
                   - sum(v[y - k] for k in range(2, 13)))
        edges.append(max(range(best - 2, best + 3), key=lambda y: v[y] - v[y - 1]))
    return edges


def mae(a, b):
    return sum(ImageStat.Stat(ImageChops.difference(a, b)).mean) / 3


source = Image.open(BASELINE["source_path"]).convert("RGB")
target = Image.open(RESULT).convert("RGB")
if source.size != target.size or list(source.size) != BASELINE["source_dimensions"]:
    raise ValueError("画幅改变，不能直接使用原坐标测量")

source_edges, target_edges = counter_edges(source), counter_edges(target)
if source_edges != BASELINE["checks"][0]["source_y"]:
    raise ValueError("源图边线与预先登记不一致，需要核实而不是更改基准")
report = {
    "source_path": BASELINE["source_path"],
    "result_path": str(RESULT),
    "dimensions": list(source.size),
    "counter": {
        "check_id": "COUNTER-Y-01", "source_y": source_edges,
        "result_y": target_edges,
        "delta_y": [b - a for a, b in zip(source_edges, target_edges)],
        "method": "未遮挡左右边条亮度的持续木色→浅色饰板跃变，0起算",
        "limit": "只检查左右两条边条，不等于整张柜台或三维支撑验收",
    },
    "patch_matches": [],
    "limit": BASELINE["measurement_limit"],
}
for check in BASELINE["checks"]:
    if "roi" not in check:
        continue
    x0, y0, x1, y1 = check["roi"]
    patch = source.crop((x0, y0, x1, y1))
    candidates = []
    for dy in range(-24, 25):
        for dx in range(-24, 25):
            moved = target.crop((x0 + dx, y0 + dy, x1 + dx, y1 + dy))
            candidates.append((mae(patch, moved), dx, dy))
    error, dx, dy = min(candidates)
    report["patch_matches"].append({
        "check_id": check["id"], "source_roi": check["roi"],
        "mae_at_original_position_0_to_255": round(mae(patch, target.crop(tuple(check["roi"]))), 3),
        "best_patch_translation_dx_dy": [dx, dy],
        "mae_at_best_translation_0_to_255": round(error, 3),
        "search_radius_px": 24,
        "limit": "完整预定矩形块的RGB平均绝对差搜索，含背景且允许重绘；不是物件轮廓位移或合格证据",
    })
(ROOT / "位置测量.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
print(json.dumps(report, ensure_ascii=False, indent=2))
