// Frontend localization helper exposed as `Tatai.i18n`.
import {ZH_CN} from './zh-CN.js';

function lookup(dict, key) {
  if (!dict || typeof key !== 'string' || !key) return undefined;
  let cur = dict;
  for (const part of key.split('.')) {
    if (!cur || typeof cur !== 'object' || !Object.prototype.hasOwnProperty.call(cur, part)) {
      return undefined;
    }
    cur = cur[part];
  }
  return typeof cur === 'string' ? cur : undefined;
}

function interpolate(template, vars) {
  if (!vars || typeof vars !== 'object') return template;
  return template.replace(/\{(\w+)\}/g, (_, name) => (
    Object.prototype.hasOwnProperty.call(vars, name) && vars[name] !== undefined && vars[name] !== null
      ? String(vars[name])
      : ''
  ));
}

export function createI18n({locale = 'zh-CN', locales = {'zh-CN': ZH_CN}} = {}) {
  const catalog = Object.assign({}, locales);
  let active = Object.prototype.hasOwnProperty.call(catalog, locale) ? locale : 'zh-CN';

  function t(key, vars, fallback) {
    const template = lookup(catalog[active], key) ?? lookup(catalog['zh-CN'], key) ?? (typeof fallback === 'string' ? fallback : key);
    return interpolate(template, vars);
  }

  function has(key) {
    return lookup(catalog[active], key) !== undefined || lookup(catalog['zh-CN'], key) !== undefined;
  }

  function setLocale(next) {
    if (typeof next === 'string' && Object.prototype.hasOwnProperty.call(catalog, next)) {
      active = next;
      return true;
    }
    return false;
  }

  return {
    get locale() { return active; },
    get messages() { return catalog[active] || ZH_CN; },
    locales: catalog,
    t,
    has,
    setLocale,
  };
}

export {ZH_CN};
