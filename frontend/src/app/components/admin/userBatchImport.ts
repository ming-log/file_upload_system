import { localizeBatchFailureReason } from '../batchImportErrors.ts';

export type ManagedRole = 'admin' | 'teacher';

export interface UserImportRow {
  lineNumber: number;
  role: ManagedRole;
  account: string;
  name: string;
  email: string;
  password: string;
}

export interface UserCorrectionDraft extends Omit<UserImportRow, 'password'> {
  password: string;
  originalPassword: string;
}

export interface ImportIssue {
  lineNumber: number;
  message: string;
  account?: string;
}

export interface UserImportPreview {
  rows: UserImportRow[];
  issues: ImportIssue[];
}

interface BatchFailureLike {
  row_id: number | string;
  reason: string;
}

interface BatchResultLike {
  failures: BatchFailureLike[];
}

export interface MappedImportFailure extends ImportIssue {
  rowIndex: number;
  reason: string;
}

interface CsvLineResult {
  fields: string[];
  error?: string;
}

function splitCsvLine(line: string): CsvLineResult {
  const fields: string[] = [];
  let current = '';
  let quoted = false;
  let closedQuote = false;

  for (let i = 0; i < line.length; i += 1) {
    const char = line[i];
    if (char === '"') {
      if (quoted && line[i + 1] === '"') {
        current += '"';
        i += 1;
      } else if (!quoted && current.trim()) {
        return { fields, error: '引号必须包住整个字段，不能出现在未加引号的文本中' };
      } else {
        quoted = !quoted;
        closedQuote = !quoted;
      }
    } else if (char === ',' && !quoted) {
      fields.push(current.trim());
      current = '';
      closedQuote = false;
    } else {
      if (closedQuote && !/\s/.test(char)) {
        return { fields, error: '字段引号闭合后存在多余内容' };
      }
      current += char;
    }
  }

  if (quoted) return { fields, error: '字段引号未闭合，请检查 CSV 内容' };
  fields.push(current.trim());
  return { fields };
}

function validateUserRows(
  candidates: UserImportRow[],
  existingAccounts: Iterable<string>,
): UserImportPreview {
  const rows: UserImportRow[] = [];
  const issues: ImportIssue[] = [];
  const existing = new Set(existingAccounts);
  const seen = new Set<string>();

  for (const candidate of candidates) {
    const row: UserImportRow = {
      ...candidate,
      account: candidate.account.trim(),
      name: candidate.name.trim(),
      email: candidate.email.trim(),
      password: candidate.password.trim(),
    };
    if (!row.account) {
      issues.push({ lineNumber: row.lineNumber, message: '账号不能为空' });
      continue;
    }
    if (!row.name) {
      issues.push({ lineNumber: row.lineNumber, account: row.account, message: '姓名不能为空' });
      continue;
    }
    if (!row.email || !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(row.email)) {
      issues.push({ lineNumber: row.lineNumber, account: row.account, message: '邮箱不能为空且格式必须正确' });
      continue;
    }
    if (row.password.length < 6) {
      issues.push({ lineNumber: row.lineNumber, account: row.account, message: '每条记录必须填写至少 6 位的独立初始密码' });
      continue;
    }
    if (existing.has(row.account) || seen.has(row.account)) {
      issues.push({ lineNumber: row.lineNumber, account: row.account, message: `账号“${row.account}”已存在或在本批次中重复` });
      continue;
    }
    seen.add(row.account);
    rows.push(row);
  }

  return { rows, issues };
}

export function validateUserImportRows(
  rows: UserImportRow[],
  existingAccounts: Iterable<string> = [],
): UserImportPreview {
  return validateUserRows(rows, existingAccounts);
}

/** Parse administrator CSV input while retaining the original visible line number. */
export function parseUserImport(
  text: string,
  existingAccounts: Iterable<string> = [],
): UserImportPreview {
  const candidates: UserImportRow[] = [];
  const issues: ImportIssue[] = [];
  const lines = text.split(/\r?\n/);

  lines.forEach((line, index) => {
    const lineNumber = index + 1;
    if (!line.trim()) return;

    // A pasted header is accepted, but is not treated as a data row.
    if (index === 0 && /^角色\s*,\s*账号/.test(line)) return;

    const parsed = splitCsvLine(line);
    if (parsed.error) {
      issues.push({ lineNumber, message: parsed.error });
      return;
    }
    if (parsed.fields.length !== 5) {
      issues.push({
        lineNumber,
        message: `列数必须正好为 5，当前为 ${parsed.fields.length} 列；不会截断或猜测缺失字段`,
      });
      return;
    }

    const [roleText, account, name, email, password] = parsed.fields;
    const role = roleText === '管理员' || roleText === 'admin'
      ? 'admin'
      : roleText === '教师' || roleText === 'teacher'
        ? 'teacher'
        : null;
    if (!role) {
      issues.push({ lineNumber, account, message: '角色应为“管理员”或“教师”' });
      return;
    }
    candidates.push({ lineNumber, role, account, name, email, password });
  });

  const validated = validateUserRows(candidates, existingAccounts);
  return {
    rows: validated.rows,
    issues: [...issues, ...validated.issues].sort((a, b) => a.lineNumber - b.lineNumber),
  };
}

export function toUserBatchInputs(rows: UserImportRow[]) {
  return rows.map(({ role, account, name, email, password }) => ({
    role,
    account,
    name,
    email,
    password,
  }));
}

export function createUserCorrectionDrafts(rows: UserImportRow[]): UserCorrectionDraft[] {
  return rows.map(row => ({ ...row, password: '', originalPassword: row.password }));
}

export function resolveUserCorrectionDrafts(drafts: UserCorrectionDraft[]): UserImportRow[] {
  return drafts.map(({ originalPassword, ...row }) => ({
    ...row,
    password: row.password.trim() || originalPassword,
  }));
}

/**
 * Administrator batch failures use the request index (zero based) as row_id.
 * Keep the original visible line number for the result and correction views.
 */
export function mapUserBatchFailures(
  result: BatchResultLike,
  sentRows: UserImportRow[],
): MappedImportFailure[] {
  return result.failures.map(failure => {
    let rowIndex = -1;
    if (typeof failure.row_id === 'number') {
      rowIndex = failure.row_id;
    } else {
      rowIndex = sentRows.findIndex(row => row.account === failure.row_id);
    }
    const row = rowIndex >= 0 ? sentRows[rowIndex] : undefined;
    const reason = localizeBatchFailureReason(failure.reason);
    return {
      rowIndex,
      lineNumber: row?.lineNumber ?? 0,
      account: row?.account ?? String(failure.row_id),
      reason,
      message: reason,
    };
  });
}

export function rowsForUserRetry(
  sentRows: UserImportRow[],
  failures: MappedImportFailure[],
): UserImportRow[] {
  const indexes = new Set(
    failures.map(failure => failure.rowIndex).filter(index => index >= 0),
  );
  return sentRows.filter((_, index) => indexes.has(index));
}

export function successfulUserAccounts(
  sentRows: UserImportRow[],
  failures: MappedImportFailure[],
): string[] {
  if (failures.some(failure => failure.rowIndex < 0)) return [];
  const failed = new Set(failures.map(failure => failure.rowIndex));
  return sentRows.filter((_, index) => !failed.has(index)).map(row => row.account);
}
