const REASON_MESSAGES: Record<string, string> = {
  DUPLICATE_ACCOUNT: '账号已存在，或与学生的登录账号冲突',
  DUPLICATE_STUDENT_ID: '该学号在本校已存在',
  DUPLICATE_EMAIL: '邮箱已被其他账号使用',
  MISSING_REQUIRED_FIELD: '必填字段缺失',
  INVALID_ROLE: '角色必须为管理员或教师',
  INVALID_EMAIL_FORMAT: '邮箱格式不正确',
  FIELD_TOO_LONG: '字段内容超过长度限制',
  EMPTY_BATCH: '没有可提交的记录',
  BATCH_LIMIT_EXCEEDED: '批量记录超过数量上限',
  PASSWORD_TOO_SHORT: '密码至少需要 6 位',
  PASSWORD_TOO_LONG: '密码超过长度限制',
  PASSWORD_TOO_COMMON: '密码过于常见，请使用更独立的密码',
  WEAK_PASSWORD: '密码强度不足，请使用更独立的密码',
  INVALID_INITIAL_PASSWORD: '初始密码至少需要 6 位',
  STORAGE_FAILED: '保存失败，请稍后重试',
  STORAGE_TIMEOUT: '保存超时，请稍后重试',
};

/** Convert stable backend batch error codes into user-facing Chinese text. */
export function localizeBatchFailureReason(reason: string): string {
  const normalized = reason.trim();
  if (!normalized) return '操作失败，请稍后重试';
  if (REASON_MESSAGES[normalized]) return REASON_MESSAGES[normalized];
  if (/^[\u3400-\u9fff]/.test(normalized)) return normalized;
  if (normalized.startsWith('DUPLICATE_')) return '数据重复，请检查账号、学号或邮箱是否已存在';
  if (normalized.startsWith('INVALID_') || normalized.endsWith('_INVALID')) return '填写内容不符合要求，请检查后重试';
  if (normalized.endsWith('_NOT_FOUND')) return '关联数据不存在，请刷新后重试';
  if (normalized.startsWith('STORAGE_')) return '保存失败，请稍后重试';
  return `操作失败（${normalized}）`;
}
