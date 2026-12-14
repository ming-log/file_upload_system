export interface AssignmentSearchItem {
  title: string;
  courseName: string;
}

export function matchesAssignmentSearch(
  item: AssignmentSearchItem,
  query: string,
): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  return item.title.toLowerCase().includes(q) || item.courseName.toLowerCase().includes(q);
}

/** 教师端文件类型为互斥集合：“所有文件”不能和其他扩展名同时选中。 */
export function toggleExclusiveAllowedType(current: string[], type: string): string[] {
  if (current.includes(type)) {
    return current.filter(item => item !== type);
  }
  if (type === '*') return ['*'];
  return [...current.filter(item => item !== '*'), type];
}

export function validateAssignmentSize(sizeMB: number): string | null {
  if (!Number.isFinite(sizeMB) || sizeMB < 1 || sizeMB > 500) {
    return '单个文件大小限制须为 1–500 MiB';
  }
  return null;
}

export function isValidDeadlineValue(value: string): boolean {
  if (!value) return false;
  const time = Date.parse(value);
  return Number.isFinite(time);
}

/**
 * 名单状态和搜索都在浏览器现有数组上完成，不增加新的分页/总量接口。
 * 返回顺序保持班级名单原顺序，便于教师稳定核对。
 */
export function filterAssignmentRoster<T extends { id: string; studentId: string; name: string }>(
  students: T[],
  submittedStudentIds: ReadonlySet<string>,
  filter: 'all' | 'submitted' | 'missing',
  query: string,
): T[] {
  const q = query.trim().toLowerCase();
  return students.filter(student => {
    const submitted = submittedStudentIds.has(student.id);
    if (filter === 'submitted' && !submitted) return false;
    if (filter === 'missing' && submitted) return false;
    if (!q) return true;
    return student.name.toLowerCase().includes(q) || student.studentId.toLowerCase().includes(q);
  });
}

/** 保守处理姓名/学号导出：防 CSV 公式注入并正确加引号。 */
export function csvCell(value: unknown): string {
  let text = value == null ? '' : String(value);
  if (/^[=+\-@]/.test(text)) text = `'${text}`;
  return `"${text.replace(/"/g, '""')}"`;
}

export function missingRosterCsv(
  title: string,
  students: { studentId: string; name: string }[],
): string {
  const rows = [
    ['作业', '学号', '姓名', '提交状态'],
    ...students.map(student => [title, student.studentId, student.name, '未提交']),
  ];
  return '\uFEFF' + rows.map(row => row.map(csvCell).join(',')).join('\r\n');
}

export interface DeadlineResolutionInput {
  displayedValue: string;
  originalDeadline: string | null;
  originalDisplayedValue: string;
  nowMs: number;
  parseMs: (value: string) => number | null;
}

export interface DeadlineResolution {
  deadline: string;
  keptOriginal: boolean;
  error: string | null;
}

/**
 * datetime-local 默认只有分钟精度。编辑时只要显示值仍等于原值，就回传原始
 * 截止字符串以保留秒；只有真正修改的截止才要求严格晚于当前北京时间。
 */
export function resolveAssignmentDeadlineForSave(
  input: DeadlineResolutionInput,
): DeadlineResolution {
  const {
    displayedValue, originalDeadline, originalDisplayedValue, nowMs, parseMs,
  } = input;
  if (originalDeadline && originalDisplayedValue && displayedValue === originalDisplayedValue) {
    return { deadline: originalDeadline, keptOriginal: true, error: null };
  }
  if (!displayedValue) {
    return { deadline: displayedValue, keptOriginal: false, error: '请设置提交截止时间' };
  }
  const deadlineMs = parseMs(displayedValue);
  if (deadlineMs === null || !Number.isFinite(deadlineMs)) {
    return { deadline: displayedValue, keptOriginal: false, error: '请设置有效的截止时间' };
  }
  if (deadlineMs <= nowMs) {
    return { deadline: displayedValue, keptOriginal: false, error: '提交截止时间必须严格晚于当前北京时间' };
  }
  return { deadline: displayedValue, keptOriginal: false, error: null };
}
