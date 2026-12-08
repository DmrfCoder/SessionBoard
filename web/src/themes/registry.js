import { createPeachCatDecorations } from './peach-cat.js';

export const DEFAULT_THEME_ID = 'classic';
export const THEME_STORAGE_KEY = 'tatai.ui.theme';

export const THEMES = Object.freeze([
  Object.freeze({
    id: 'classic',
    name: '经典原版',
    icon: '🧊',
    badge: '默认',
    description: '简洁克制的专业浅色界面，无额外装饰与样式覆盖。',
    swatchClass: 'cn-theme-swatch-classic',
    createDecorations: null,
  }),
  Object.freeze({
    id: 'peach-cat',
    name: '蜜桃金点猫',
    icon: '🍑',
    badge: '手账插画',
    description: '蜜桃奶油手账方格、深梅子描边与 3 枚轻量化金点猫贴纸。',
    swatchClass: 'cn-theme-swatch-peach-cat',
    createDecorations: createPeachCatDecorations,
  }),
]);

export function listThemes() {
  return THEMES;
}

export function getTheme(id) {
  return THEMES.find((theme) => theme.id === id);
}

export function normalizeThemeId(id) {
  return getTheme(id)?.id ?? DEFAULT_THEME_ID;
}
