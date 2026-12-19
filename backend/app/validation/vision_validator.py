import base64
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path


from app.config import settings, make_llm_client

logger = logging.getLogger(__name__)

VISION_VALIDATION_PROMPT = """依据用户最终要求核对可见形态、比例、位置、特征和连接关系。
源码摘要只供定位，独立装配件可分离。仅将有清晰图像证据的矛盾判为不符。
不从无标尺图片推测精确尺寸。遮挡、证据不足或置信度低于 0.7 时返回 null 并说明原因。
只输出 JSON，包含 is_match (true/false/null)、confidence (0..1)、issues 和 suggestions（字符串数组）。"""


@dataclass
class VisionValidationResult:
    # True = matches description, False = mismatch (triggers a fix retry),
    # None = INDETERMINATE (could not evaluate — no renders / parse failure).
    # Indeterminate must never read as a pass: it does not flip success, does not
    # trigger a fix, and is surfaced honestly in the inspect report.
    is_match: bool | None
    confidence: float
    issues: list[str] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)


class VisionValidator:
    def __init__(self):
        self._client = None

    @property
    def client(self):
        if self._client is None:
            if not settings.has_llm_credentials:
                raise RuntimeError(settings.llm_credentials_error)
            self._client = make_llm_client()
        return self._client

    async def validate(
        self,
        user_description: str,
        render_paths: list[Path],
        code: str,
    ) -> VisionValidationResult:
        # Encode images as base64
        image_blocks = []
        for path in render_paths:
            if path.exists():
                data = base64.standard_b64encode(path.read_bytes()).decode("utf-8")
                image_blocks.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{data}"},
                })

        if not image_blocks:
            # No images to judge — INDETERMINATE, not a pass (was is_match=True).
            return VisionValidationResult(
                is_match=None, confidence=0.0,
                issues=["无渲染图可用，视觉校验未执行"], suggestions=[]
            )

        # Build code summary (truncated for context)
        code_summary = ""
        if code:
            code_lines = code.strip().splitlines()
            # Extract parameter section and show_object count
            param_lines = [l for l in code_lines[:30] if "=" in l and not l.strip().startswith("#") and not l.strip().startswith("import")]
            show_count = sum(1 for l in code_lines if "show_object" in l)
            union_count = sum(1 for l in code_lines if ".union(" in l)
            cut_count = sum(1 for l in code_lines if ".cut(" in l)
            code_summary = (
                f"\n\n代码信息: {len(code_lines)} 行, "
                f"show_object调用 {show_count} 次, "
                f"union操作 {union_count} 次, cut操作 {cut_count} 次\n"
                f"参数: {'; '.join(param_lines[:10])}"
            )

        # Build messages
        content = [
            {"type": "text", "text": f"用户描述: {user_description}{code_summary}\n\n以下 4 张图是前/右/顶/等轴测 4 个角度:"},
        ]
        content.extend(image_blocks)
        try:
            response = await self.client.chat.completions.create(
                stream=True,
                model=settings.llm_model,
                temperature=0.3,
                messages=[
                    {"role": "system", "content": VISION_VALIDATION_PROMPT},
                    {"role": "user", "content": content},
                ],
            )

            text = response.choices[0].message.content.strip()
            # Strip markdown fences
            if text.startswith("```"):
                text = text.split("\n", 1)[1]
                if text.endswith("```"):
                    text = text[:-3]
                text = text.strip()

            parsed = json.loads(text)
            match = parsed.get("is_match")
            confidence = parsed.get("confidence")
            if type(confidence) not in (float, int) or not 0 <= confidence <= 1:
                raise ValueError("invalid visual confidence")
            if not isinstance(match, bool) or confidence < 0.7:
                return VisionValidationResult(
                    is_match=None, confidence=confidence,
                    issues=parsed.get("issues") or ["视觉证据不足，无法确定是否匹配"],
                )
            return VisionValidationResult(
                is_match=match, confidence=confidence,
                issues=parsed.get("issues", []), suggestions=parsed.get("suggestions", []),
            )
        except Exception as e:
            logger.warning(f"Vision validation failed: {e}")
            # Parse/LLM failure — INDETERMINATE, not a pass (was is_match=True).
            return VisionValidationResult(
                is_match=None, confidence=0.0,
                issues=["视觉校验解析失败，结果不可信"], suggestions=[]
            )
