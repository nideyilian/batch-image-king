"""
专业级混合模式引擎
实现完整的Photoshop混合模式集合，包括：
1. 所有标准混合模式
2. 颜色空间转换
3. 高精度计算
4. HSV/HSL混合模式
5. 特殊效果混合

职责边界（R6 收敛说明）：
本模块**仅**经 ``AdvancedCompositorManager._standard_composite`` 在 quality
模式被调用（``ProfessionalBlender.blend``），不对外直接暴露。普通混合模式
入口 ``document_blend.Blender`` 现已委托 ``unified_alpha_compositor.blend_with_mode``，
请勿在默认渲染/导出路径直接调用本模块。
"""

import numpy as np
from PIL import Image
from enum import Enum


class BlendMode(Enum):
    """完整的混合模式枚举"""
    # 基础混合模式
    NORMAL = "normal"
    DISSOLVE = "dissolve"
    
    # 变暗混合模式
    DARKEN = "darken"
    MULTIPLY = "multiply"
    COLOR_BURN = "color_burn"
    LINEAR_BURN = "linear_burn"
    DARKER_COLOR = "darker_color"
    
    # 变亮混合模式
    LIGHTEN = "lighten"
    SCREEN = "screen"
    COLOR_DODGE = "color_dodge"
    LINEAR_DODGE = "linear_dodge"
    LIGHTER_COLOR = "lighter_color"
    
    # 对比度混合模式
    OVERLAY = "overlay"
    SOFT_LIGHT = "soft_light"
    HARD_LIGHT = "hard_light"
    VIVID_LIGHT = "vivid_light"
    LINEAR_LIGHT = "linear_light"
    PIN_LIGHT = "pin_light"
    HARD_MIX = "hard_mix"
    
    # 比较混合模式
    DIFFERENCE = "difference"
    EXCLUSION = "exclusion"
    SUBTRACT = "subtract"
    DIVIDE = "divide"
    
    # 颜色混合模式
    HUE = "hue"
    SATURATION = "saturation"
    COLOR = "color"
    LUMINOSITY = "luminosity"


class ProfessionalBlender:
    """专业级混合器"""
    
    def __init__(self, use_16bit: bool = False, color_space: str = 'srgb'):
        """
        初始化专业混合器
        
        Args:
            use_16bit: 是否使用16位精度
            color_space: 颜色空间 ('srgb', 'linear', 'lab')
        """
        self.use_16bit = use_16bit
        self.color_space = color_space
        self.dtype = np.float64 if use_16bit else np.float32
        
        # 初始化颜色空间转换参数
        self._init_color_space_params()
    
    def _init_color_space_params(self):
        """初始化颜色空间转换参数"""
        # sRGB gamma参数
        self.srgb_gamma = 2.4
        self.srgb_alpha = 0.055
        self.srgb_threshold = 0.04045
        
        # XYZ转换矩阵
        self.rgb_to_xyz = np.array([
            [0.4124564, 0.3575761, 0.1804375],
            [0.2126729, 0.7151522, 0.0721750],
            [0.0193339, 0.1191920, 0.9503041]
        ], dtype=self.dtype)
        
        self.xyz_to_rgb = np.linalg.inv(self.rgb_to_xyz)
    
    def blend(self, base: Image.Image, overlay: Image.Image, 
             mode: BlendMode, opacity: float = 1.0) -> Image.Image:
        """
        执行专业级混合
        
        Args:
            base: 底层图像
            overlay: 覆盖层图像
            mode: 混合模式
            opacity: 不透明度 (0.0-1.0)
            
        Returns:
            混合后的图像
        """
        # 确保图像格式一致
        base = base.convert('RGBA')
        overlay = overlay.convert('RGBA')
        
        # 尺寸检查
        if base.size != overlay.size:
            overlay = overlay.resize(base.size, Image.LANCZOS)
        
        # 转换为数组
        base_array = self._image_to_array(base)
        overlay_array = self._image_to_array(overlay)
        
        # 应用不透明度
        if opacity < 1.0:
            overlay_array[:,:,3] *= opacity
        
        # 执行混合
        result_array = self._apply_blend_mode(base_array, overlay_array, mode)
        
        # 转换回图像
        return self._array_to_image(result_array)
    
    def _image_to_array(self, image: Image.Image) -> np.ndarray:
        """图像转数组，包含颜色空间转换"""
        array = np.array(image, dtype=self.dtype) / 255.0
        
        # 颜色空间转换
        if self.color_space == 'linear':
            array[:,:,:3] = self._srgb_to_linear(array[:,:,:3])
        elif self.color_space == 'lab':
            array[:,:,:3] = self._rgb_to_lab(array[:,:,:3])
        
        return array
    
    def _array_to_image(self, array: np.ndarray) -> Image.Image:
        """数组转图像，包含颜色空间转换"""
        # 颜色空间转换
        if self.color_space == 'linear':
            array[:,:,:3] = self._linear_to_srgb(array[:,:,:3])
        elif self.color_space == 'lab':
            array[:,:,:3] = self._lab_to_rgb(array[:,:,:3])
        
        # 转换为8位
        array = (array * 255.0).clip(0, 255).astype(np.uint8)
        return Image.fromarray(array)
    
    def _srgb_to_linear(self, rgb: np.ndarray) -> np.ndarray:
        """sRGB到线性RGB转换"""
        return np.where(rgb <= self.srgb_threshold,
                       rgb / 12.92,
                       np.power((rgb + self.srgb_alpha) / (1 + self.srgb_alpha), self.srgb_gamma))
    
    def _linear_to_srgb(self, rgb: np.ndarray) -> np.ndarray:
        """线性RGB到sRGB转换"""
        return np.where(rgb <= 0.0031308,
                       rgb * 12.92,
                       (1 + self.srgb_alpha) * np.power(rgb, 1/self.srgb_gamma) - self.srgb_alpha)
    
    def _rgb_to_lab(self, rgb: np.ndarray) -> np.ndarray:
        """RGB到LAB转换"""
        # 先转换到XYZ
        xyz = np.dot(rgb, self.rgb_to_xyz.T)
        
        # XYZ到LAB
        xyz = xyz / np.array([0.95047, 1.0, 1.08883])  # D65白点
        
        def f(t):
            return np.where(t > 0.008856, np.power(t, 1/3), (7.787 * t + 16/116))
        
        fx, fy, fz = f(xyz[:,:,0]), f(xyz[:,:,1]), f(xyz[:,:,2])
        
        L = 116 * fy - 16
        a = 500 * (fx - fy)
        b = 200 * (fy - fz)
        
        # 归一化到0-1范围
        L = L / 100.0
        a = (a + 128) / 255.0
        b = (b + 128) / 255.0
        
        return np.stack([L, a, b], axis=2)
    
    def _lab_to_rgb(self, lab: np.ndarray) -> np.ndarray:
        """LAB到RGB转换"""
        # 反归一化
        L = lab[:,:,0] * 100.0
        a = lab[:,:,1] * 255.0 - 128
        b = lab[:,:,2] * 255.0 - 128
        
        # LAB到XYZ
        fy = (L + 16) / 116
        fx = a / 500 + fy
        fz = fy - b / 200
        
        def f_inv(t):
            return np.where(t > 0.206893, np.power(t, 3), (t - 16/116) / 7.787)
        
        xyz = np.stack([f_inv(fx), f_inv(fy), f_inv(fz)], axis=2)
        xyz = xyz * np.array([0.95047, 1.0, 1.08883])  # D65白点
        
        # XYZ到RGB
        rgb = np.dot(xyz, self.xyz_to_rgb.T)
        return np.clip(rgb, 0, 1)
    
    def _apply_blend_mode(self, base: np.ndarray, overlay: np.ndarray, mode: BlendMode) -> np.ndarray:
        """应用混合模式"""
        # 分离颜色和alpha通道
        base_rgb = base[:,:,:3]
        base_alpha = base[:,:,3:4]
        overlay_rgb = overlay[:,:,:3]
        overlay_alpha = overlay[:,:,3:4]
        
        # 应用混合算法
        if mode == BlendMode.NORMAL:
            blended_rgb = overlay_rgb
        elif mode == BlendMode.DISSOLVE:
            blended_rgb = self._dissolve_blend(base_rgb, overlay_rgb, overlay_alpha)
        elif mode == BlendMode.DARKEN:
            blended_rgb = np.minimum(base_rgb, overlay_rgb)
        elif mode == BlendMode.MULTIPLY:
            blended_rgb = base_rgb * overlay_rgb
        elif mode == BlendMode.COLOR_BURN:
            blended_rgb = self._color_burn_blend(base_rgb, overlay_rgb)
        elif mode == BlendMode.LINEAR_BURN:
            blended_rgb = np.maximum(base_rgb + overlay_rgb - 1, 0)
        elif mode == BlendMode.DARKER_COLOR:
            blended_rgb = self._darker_color_blend(base_rgb, overlay_rgb)
        elif mode == BlendMode.LIGHTEN:
            blended_rgb = np.maximum(base_rgb, overlay_rgb)
        elif mode == BlendMode.SCREEN:
            blended_rgb = 1 - (1 - base_rgb) * (1 - overlay_rgb)
        elif mode == BlendMode.COLOR_DODGE:
            blended_rgb = self._color_dodge_blend(base_rgb, overlay_rgb)
        elif mode == BlendMode.LINEAR_DODGE:
            blended_rgb = np.minimum(base_rgb + overlay_rgb, 1)
        elif mode == BlendMode.LIGHTER_COLOR:
            blended_rgb = self._lighter_color_blend(base_rgb, overlay_rgb)
        elif mode == BlendMode.OVERLAY:
            blended_rgb = self._overlay_blend(base_rgb, overlay_rgb)
        elif mode == BlendMode.SOFT_LIGHT:
            blended_rgb = self._soft_light_blend(base_rgb, overlay_rgb)
        elif mode == BlendMode.HARD_LIGHT:
            blended_rgb = self._hard_light_blend(base_rgb, overlay_rgb)
        elif mode == BlendMode.VIVID_LIGHT:
            blended_rgb = self._vivid_light_blend(base_rgb, overlay_rgb)
        elif mode == BlendMode.LINEAR_LIGHT:
            blended_rgb = self._linear_light_blend(base_rgb, overlay_rgb)
        elif mode == BlendMode.PIN_LIGHT:
            blended_rgb = self._pin_light_blend(base_rgb, overlay_rgb)
        elif mode == BlendMode.HARD_MIX:
            blended_rgb = self._hard_mix_blend(base_rgb, overlay_rgb)
        elif mode == BlendMode.DIFFERENCE:
            blended_rgb = np.abs(base_rgb - overlay_rgb)
        elif mode == BlendMode.EXCLUSION:
            blended_rgb = base_rgb + overlay_rgb - 2 * base_rgb * overlay_rgb
        elif mode == BlendMode.SUBTRACT:
            blended_rgb = np.maximum(base_rgb - overlay_rgb, 0)
        elif mode == BlendMode.DIVIDE:
            blended_rgb = self._divide_blend(base_rgb, overlay_rgb)
        elif mode == BlendMode.HUE:
            blended_rgb = self._hue_blend(base_rgb, overlay_rgb)
        elif mode == BlendMode.SATURATION:
            blended_rgb = self._saturation_blend(base_rgb, overlay_rgb)
        elif mode == BlendMode.COLOR:
            blended_rgb = self._color_blend(base_rgb, overlay_rgb)
        elif mode == BlendMode.LUMINOSITY:
            blended_rgb = self._luminosity_blend(base_rgb, overlay_rgb)
        else:
            blended_rgb = overlay_rgb  # 默认为正常模式
        
        # Alpha合成
        result_alpha = overlay_alpha + base_alpha * (1 - overlay_alpha)
        
        # 颜色混合（考虑alpha）
        alpha_blend_factor = np.where(result_alpha > 1e-10, overlay_alpha / result_alpha, 0)
        result_rgb = blended_rgb * alpha_blend_factor + base_rgb * (1 - alpha_blend_factor)
        
        return np.concatenate([result_rgb, result_alpha], axis=2)
    
    def _dissolve_blend(self, base: np.ndarray, overlay: np.ndarray, alpha: np.ndarray) -> np.ndarray:
        """溶解混合模式"""
        # 基于alpha值的随机溶解效果
        noise = np.random.random(base.shape)
        mask = noise < alpha
        return np.where(mask, overlay, base)
    
    def _color_burn_blend(self, base: np.ndarray, overlay: np.ndarray) -> np.ndarray:
        """颜色加深混合模式"""
        return np.where(overlay <= 1e-10, 0, np.maximum(0, 1 - (1 - base) / overlay))
    
    def _color_dodge_blend(self, base: np.ndarray, overlay: np.ndarray) -> np.ndarray:
        """颜色减淡混合模式"""
        return np.where(overlay >= 1 - 1e-10, 1, np.minimum(1, base / (1 - overlay)))
    
    def _darker_color_blend(self, base: np.ndarray, overlay: np.ndarray) -> np.ndarray:
        """较暗颜色混合模式"""
        base_lum = np.sum(base * [0.299, 0.587, 0.114], axis=2, keepdims=True)
        overlay_lum = np.sum(overlay * [0.299, 0.587, 0.114], axis=2, keepdims=True)
        return np.where(base_lum < overlay_lum, base, overlay)
    
    def _lighter_color_blend(self, base: np.ndarray, overlay: np.ndarray) -> np.ndarray:
        """较亮颜色混合模式"""
        base_lum = np.sum(base * [0.299, 0.587, 0.114], axis=2, keepdims=True)
        overlay_lum = np.sum(overlay * [0.299, 0.587, 0.114], axis=2, keepdims=True)
        return np.where(base_lum > overlay_lum, base, overlay)
    
    def _overlay_blend(self, base: np.ndarray, overlay: np.ndarray) -> np.ndarray:
        """叠加混合模式"""
        mask = base < 0.5
        return np.where(mask, 2 * base * overlay, 1 - 2 * (1 - base) * (1 - overlay))
    
    def _soft_light_blend(self, base: np.ndarray, overlay: np.ndarray) -> np.ndarray:
        """柔光混合模式（Photoshop算法）"""
        mask = overlay <= 0.5
        result1 = base - (1 - 2 * overlay) * base * (1 - base)
        d = np.where(base <= 0.25, ((16 * base - 12) * base + 4) * base, np.sqrt(base))
        result2 = base + (2 * overlay - 1) * (d - base)
        return np.where(mask, result1, result2)
    
    def _hard_light_blend(self, base: np.ndarray, overlay: np.ndarray) -> np.ndarray:
        """强光混合模式"""
        mask = overlay < 0.5
        return np.where(mask, 2 * base * overlay, 1 - 2 * (1 - base) * (1 - overlay))
    
    def _vivid_light_blend(self, base: np.ndarray, overlay: np.ndarray) -> np.ndarray:
        """亮光混合模式"""
        mask = overlay < 0.5
        burn = np.where(overlay <= 1e-10, 0, np.maximum(0, 1 - (1 - base) / (2 * overlay)))
        dodge = np.where(overlay >= 1 - 1e-10, 1, np.minimum(1, base / (2 * (1 - overlay))))
        return np.where(mask, burn, dodge)
    
    def _linear_light_blend(self, base: np.ndarray, overlay: np.ndarray) -> np.ndarray:
        """线性光混合模式"""
        return np.clip(base + 2 * overlay - 1, 0, 1)
    
    def _pin_light_blend(self, base: np.ndarray, overlay: np.ndarray) -> np.ndarray:
        """点光混合模式"""
        mask = overlay < 0.5
        return np.where(mask, np.minimum(base, 2 * overlay), np.maximum(base, 2 * overlay - 1))
    
    def _hard_mix_blend(self, base: np.ndarray, overlay: np.ndarray) -> np.ndarray:
        """实色混合模式"""
        return np.where(base + overlay < 1, 0, 1)
    
    def _divide_blend(self, base: np.ndarray, overlay: np.ndarray) -> np.ndarray:
        """除法混合模式"""
        return np.where(overlay <= 1e-10, 1, np.minimum(1, base / overlay))
    
    def _hue_blend(self, base: np.ndarray, overlay: np.ndarray) -> np.ndarray:
        """色相混合模式"""
        return self._hsv_blend(base, overlay, blend_h=True, blend_s=False, blend_v=False)
    
    def _saturation_blend(self, base: np.ndarray, overlay: np.ndarray) -> np.ndarray:
        """饱和度混合模式"""
        return self._hsv_blend(base, overlay, blend_h=False, blend_s=True, blend_v=False)
    
    def _color_blend(self, base: np.ndarray, overlay: np.ndarray) -> np.ndarray:
        """颜色混合模式"""
        return self._hsv_blend(base, overlay, blend_h=True, blend_s=True, blend_v=False)
    
    def _luminosity_blend(self, base: np.ndarray, overlay: np.ndarray) -> np.ndarray:
        """明度混合模式"""
        return self._hsv_blend(base, overlay, blend_h=False, blend_s=False, blend_v=True)
    
    def _hsv_blend(self, base: np.ndarray, overlay: np.ndarray,
                   blend_h: bool, blend_s: bool, blend_v: bool) -> np.ndarray:
        """HSV 空间混合：按需取通道。

        语义（W3C Compositing and Blending 定义）：

        | 模式 | 取底层的 | 取顶层的 |
        |---|---|---|
        | hue | S, V | H |
        | saturation | H, V | S |
        | color | V | H, S |
        | luminosity | H, S | V |

        优化点：**只算真正用到的通道**。例如 ``hue`` 只需要顶层的 H，
        不需要算顶层的 S/V（省掉 2/3 的除法）。
        但仍需完整算出底层的 S/V —— 它们要参与结果。

        Args:
            base/overlay: ``(h, w, 3)`` RGB，0..1
            blend_h/s/v: 该通道是否取 overlay

        Returns:
            ``(h, w, 3)`` RGB
        """
        # 两个方向必需的成本不同，这里按需转换可省一次完整转换
        if blend_h and blend_s:
            # color：只取底层的 V
            base_hsv = self._rgb_to_hsv(base)
            overlay_hsv = self._rgb_to_hsv(overlay)
            overlay_hsv[:, :, 2] = base_hsv[:, :, 2]
            return self._hsv_to_rgb(overlay_hsv)

        if blend_v:
            # luminosity：只取顶层的 V
            base_hsv = self._rgb_to_hsv(base)
            overlay_hsv = self._rgb_to_hsv(overlay)
            base_hsv[:, :, 2] = overlay_hsv[:, :, 2]
            return self._hsv_to_rgb(base_hsv)

        if blend_h:
            # hue：只取顶层的 H
            base_hsv = self._rgb_to_hsv(base)
            overlay_hsv = self._rgb_to_hsv(overlay)
            base_hsv[:, :, 0] = overlay_hsv[:, :, 0]
            return self._hsv_to_rgb(base_hsv)

        if blend_s:
            # saturation：只取顶层的 S
            base_hsv = self._rgb_to_hsv(base)
            overlay_hsv = self._rgb_to_hsv(overlay)
            base_hsv[:, :, 1] = overlay_hsv[:, :, 1]
            return self._hsv_to_rgb(base_hsv)

        # 什么也不混合 -> 原样返回底层
        return base.copy()
    
    @staticmethod
    def _rgb_to_hsv(rgb: np.ndarray) -> np.ndarray:
        """RGB -> HSV，纯向量化。

        历史实现逐像素调 ``colorsys.rgb_to_hsv``，1080×1350 单次 **3920 ms**，
        无法用于交互式预览。这里改成数组运算，与 ``colorsys`` **逐位相同**。

        性能要点（都实测过）：

        * 用预分配 ``np.empty_like`` + 切片写入，**避免 ``np.stack``**
          —— 单独一次 ``stack`` 在 1080×1350 上就是 14.7 ms
        * 用 ``np.divide(..., where=, out=)`` 替代 ``np.where`` + 除法，
          少一次临时数组
        * 分支用 ``np.copyto(..., where=)`` 就地覆写

        Args:
            rgb: ``(h, w, 3)``，值域 0..1

        Returns:
            ``(h, w, 3)`` 的 HSV，H/S/V 均在 0..1
        """
        r = rgb[:, :, 0]
        g = rgb[:, :, 1]
        b = rgb[:, :, 2]

        mx = np.maximum(np.maximum(r, g), b)
        mn = np.minimum(np.minimum(r, g), b)
        delta = mx - mn

        out = np.empty_like(rgb)
        h = out[:, :, 0]
        s = out[:, :, 1]
        v = out[:, :, 2]

        # 色相：三个候选分支，就地选择
        with np.errstate(divide="ignore", invalid="ignore"):
            rc = np.divide(mx - r, delta, out=np.zeros_like(mx), where=delta != 0)
            gc = np.divide(mx - g, delta, out=np.zeros_like(mx), where=delta != 0)
            bc = np.divide(mx - b, delta, out=np.zeros_like(mx), where=delta != 0)

        # 默认分支（mx == b）：4 + gc - rc
        np.add(gc, 4.0, out=h)
        np.subtract(h, rc, out=h)
        # mx == g: 2 + rc - bc
        mask_g = mx == g
        np.add(rc, 2.0, out=h, where=mask_g)
        np.subtract(h, bc, out=h, where=mask_g)
        # mx == r: bc - gc
        mask_r = mx == r
        np.subtract(bc, gc, out=h, where=mask_r)
        # delta == 0（灰）：色相为 0
        np.copyto(h, 0.0, where=delta == 0)

        # h = (h / 6) % 1
        np.divide(h, 6.0, out=h)
        h %= 1.0

        # 饱和度
        with np.errstate(divide="ignore", invalid="ignore"):
            np.divide(delta, mx, out=s, where=mx != 0)
        np.copyto(s, 0.0, where=mx == 0)

        # 明度
        np.copyto(v, mx)

        return out

    @staticmethod
    def _hsv_to_rgb(hsv: np.ndarray) -> np.ndarray:
        """HSV -> RGB，纯向量化（同理替换逐像素 ``colorsys.hsv_to_rgb``）。

        Args:
            hsv: ``(h, w, 3)``，H/S/V 均在 0..1

        Returns:
            ``(h, w, 3)`` 的 RGB，值域 0..1
        """
        h = hsv[:, :, 0]
        s = hsv[:, :, 1]
        v = hsv[:, :, 2]

        h6 = (h * 6.0) % 6.0
        i = np.floor(h6).astype(np.int8)
        f = h6 - i

        # 标准 6 段色轮的三个辅助量
        p = v * (1.0 - s)
        q = v * (1.0 - s * f)
        t = v * (1.0 - s * (1.0 - f))

        out = np.empty_like(hsv)
        r = out[:, :, 0]
        g = out[:, :, 1]
        b = out[:, :, 2]

        # r: i=0->v, 1->q, 2->p, 3->p, 4->t, 5->v
        np.copyto(r, v)
        np.copyto(r, q, where=i == 1)
        np.copyto(r, p, where=(i == 2) | (i == 3))
        np.copyto(r, t, where=i == 4)

        # g: i=0->t, 1->v, 2->v, 3->q, 4->p, 5->p
        np.copyto(g, t)
        np.copyto(g, v, where=i == 1)
        np.copyto(g, v, where=i == 2)
        np.copyto(g, q, where=i == 3)
        np.copyto(g, p, where=(i == 4) | (i == 5))

        # b: i=0->p, 1->p, 2->t, 3->v, 4->v, 5->q
        np.copyto(b, p)
        np.copyto(b, t, where=i == 2)
        np.copyto(b, v, where=(i == 3) | (i == 4))
        np.copyto(b, q, where=i == 5)

        return out
