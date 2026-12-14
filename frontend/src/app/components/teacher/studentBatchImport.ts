import { localizeBatchFailureReason } from '../batchImportErrors.ts';

export interface StudentImportRow {
  lineNumber: number;
  studentId: string;
  name: string;
  email: string;
  password: string;
}

export interface StudentCorrectionDraft extends Omit<StudentImportRow, 'password'> {
  password: string;
  originalPassword: string;
}

export interface StudentImportIssue {
  lineNumber: number;
  message: string;
  studentId?: string;
}

export interface StudentImportPreview {
  rows: StudentImportRow[];
  issues: StudentImportIssue[];
}

interface BatchFailureLike {
  row_id: number | string;
  reason: string;
}

interface BatchResultLike {
  failures: BatchFailureLike[];
}

export interface MappedStudentFailure extends StudentImportIssue {
  rowIndex: number;
  reason: string;
}

function text(value: unknown): string {
  return String(value ?? '').trim();
}

export function validateStudentImportRows(
  candidates: StudentImportRow[],
  existingSameSchoolIds: Iterable<string> = [],
): StudentImportPreview {
  const rows: StudentImportRow[] = [];
  const issues: StudentImportIssue[] = [];
  const existing = new Set(existingSameSchoolIds);
  const seen = new Set<string>();

  for (const candidate of candidates) {
    const row: StudentImportRow = {
      ...candidate,
      studentId: candidate.studentId.trim(),
      name: candidate.name.trim(),
      email: candidate.email.trim(),
      password: candidate.password.trim(),
    };
    if (!row.studentId) {
      issues.push({ lineNumber: row.lineNumber, message: '学号不能为空' });
      continue;
    }
    if (!row.name) {
      issues.push({ lineNumber: row.lineNumber, studentId: row.studentId, message: '姓名不能为空' });
      continue;
    }
    if (row.email && !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(row.email)) {
      issues.push({ lineNumber: row.lineNumber, studentId: row.studentId, message: `邮箱“${row.email}”格式不正确` });
      continue;
    }
    if (row.password.length < 6) {
      issues.push({ lineNumber: row.lineNumber, studentId: row.studentId, message: '每条记录必须填写至少 6 位的独立初始密码' });
      continue;
    }
    if (existing.has(row.studentId) || seen.has(row.studentId)) {
      issues.push({ lineNumber: row.lineNumber, studentId: row.studentId, message: `学号“${row.studentId}”在本校已存在或本批次中重复` });
      continue;
    }
    seen.add(row.studentId);
    rows.push(row);
  }

  return { rows, issues };
}

/** Parse workbook rows without deriving a row number from the number of valid records. */
export function parseStudentSheet(
  matrix: unknown[][],
  existingSameSchoolIds: Iterable<string> = [],
): StudentImportPreview {
  const candidates: StudentImportRow[] = [];
  const [header = [], ...dataRows] = matrix;
  const headerMap = new Map(header.map((value, index) => [text(value), index]));
  const requiredHeaders = ['学号', '姓名', '初始密码'];
  const missing = requiredHeaders.filter(name => !headerMap.has(name));

  if (missing.length > 0) {
    return {
      rows: [],
      issues: [{ lineNumber: 1, message: `模板列缺失：${missing.join('、')}` }],
    };
  }

  dataRows.forEach((row, index) => {
    // The first spreadsheet row is the header, so the first data row is Excel row 2.
    const lineNumber = index + 2;
    const studentId = text(row[headerMap.get('学号')!]);
    const name = text(row[headerMap.get('姓名')!]);
    const email = headerMap.has('邮箱') ? text(row[headerMap.get('邮箱')!]) : '';
    const password = text(row[headerMap.get('初始密码')!]);
    if (!studentId && !name && !email && !password) return;
    candidates.push({ lineNumber, studentId, name, email, password });
  });

  return validateStudentImportRows(candidates, existingSameSchoolIds);
}

export function createStudentCorrectionDrafts(rows: StudentImportRow[]): StudentCorrectionDraft[] {
  return rows.map(row => ({ ...row, password: '', originalPassword: row.password }));
}

export function resolveStudentCorrectionDrafts(drafts: StudentCorrectionDraft[]): StudentImportRow[] {
  return drafts.map(({ originalPassword, ...row }) => ({
    ...row,
    password: row.password.trim() || originalPassword,
  }));
}

/**
 * Student batch failures normally carry the student number as row_id. Numeric
 * row ids are also accepted as request indexes for compatibility.
 */
export function mapStudentBatchFailures(
  result: BatchResultLike,
  sentRows: StudentImportRow[],
): MappedStudentFailure[] {
  return result.failures.map(failure => {
    let rowIndex = -1;
    if (typeof failure.row_id === 'string') {
      rowIndex = sentRows.findIndex(row => row.studentId === failure.row_id);
    } else if (Number.isInteger(failure.row_id)) {
      rowIndex = failure.row_id;
    }
    const row = rowIndex >= 0 ? sentRows[rowIndex] : undefined;
    const reason = localizeBatchFailureReason(failure.reason);
    return {
      rowIndex,
      lineNumber: row?.lineNumber ?? 0,
      studentId: row?.studentId ?? String(failure.row_id),
      reason,
      message: reason,
    };
  });
}

export function rowsForStudentRetry(
  sentRows: StudentImportRow[],
  failures: MappedStudentFailure[],
): StudentImportRow[] {
  const indexes = new Set(
    failures.map(failure => failure.rowIndex).filter(index => index >= 0),
  );
  return sentRows.filter((_, index) => indexes.has(index));
}

export function successfulStudentIds(
  sentRows: StudentImportRow[],
  failures: MappedStudentFailure[],
): string[] {
  if (failures.some(failure => failure.rowIndex < 0)) return [];
  const failed = new Set(failures.map(failure => failure.rowIndex));
  return sentRows.filter((_, index) => !failed.has(index)).map(row => row.studentId);
}
