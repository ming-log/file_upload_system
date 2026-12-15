export type Role = 'admin' | 'teacher' | 'student';

export interface User {
  id: string;
  role: 'admin' | 'teacher';
  account: string;
  name: string;
  email: string;
  /** 只写字段：读取接口不再返回密码，编辑留空表示保留。 */
  password?: string;
  emailVerified?: boolean;
  createdAt: string;
}

export type UserWriteInput = Omit<User, 'id' | 'createdAt'>;

export interface Class {
  id: string;
  school: string;
  grade: string;
  major: string;
  logo?: string;
  teacherId: string;
  teacherName?: string;
  createdAt: string;
}

export interface Student {
  id: string;
  studentId: string;
  name: string;
  email: string;
  /** 只写字段：读取接口不再返回密码，编辑留空表示保留。 */
  password?: string;
  emailVerified?: boolean;
  classId: string;
}

export type StudentWriteInput = Omit<Student, 'id' | 'classId'> & { classId?: string };

export interface Course {
  id: string;
  semester: string;
  name: string;
  classId: string;
  teacherId: string;
  teacherName?: string;
  createdAt: string;
}

export interface Assignment {
  id: string;
  title: string;
  content: string;
  courseId: string;
  allowedFileTypes: string[];
  maxFileSizeMB: number;
  /** 学生聚合接口附带的实际整单上限；旧响应缺失时不做前端猜测。 */
  maxTotalBytes?: number;
  /** 学生聚合接口附带的实际文件件数上限。 */
  maxFiles?: number;
  /** 学生聚合接口附带的实际备注字符上限。 */
  maxCommentChars?: number;
  deadline: string;
  createdAt: string;
  /** 聚合列表接口附带；旧资源接口保持不带这些字段。 */
  courseName?: string;
  teacherName?: string;
  classId?: string;
  studentCount?: number;
  submittedCount?: number;
  missingCount?: number;
}

export interface ClassSummary extends Class {
  studentCount: number;
  courseCount: number;
  assignmentCount: number;
  submissionCount: number;
}

export interface ClassSummaryResponse {
  serverNow: string;
  classes: ClassSummary[];
  totals: {
    classCount: number;
    studentCount: number;
    courseCount: number;
    assignmentCount: number;
    submissionCount: number;
  };
}

export interface AssignmentSummaryResponse {
  serverNow: string;
  assignments: Assignment[];
}

export type ArchiveStatus =
  | 'queued'
  | 'running'
  | 'ready'
  | 'failed'
  | 'deleting'
  | 'deleted';

/** 作业正式归档的只读视图；教师权限以服务端判定为准，前端同时执行本地到期防绕过。 */
export interface AssignmentArchive {
  id: string;
  assignmentId: string;
  courseId: string;
  assignmentTitle: string;
  courseName: string;
  teacherName: string;
  status: ArchiveStatus;
  progress: number;
  archiveSize: number;
  originalSize: number;
  fileCount: number;
  archivedAt: string | null;
  teacherExpiresAt: string | null;
  cleanupStatus: string;
  reminderSentAt: string | null;
  errorMessage: string | null;
  canDownload: boolean;
}

export interface AssignmentArchiveResponse {
  archive: AssignmentArchive | null;
}

export interface AdminArchiveListResponse {
  items: AssignmentArchive[];
  total: number;
}

export interface ArchiveEligibleAssignment {
  assignmentId: string;
  assignmentTitle: string;
  courseName: string;
  deadline: string;
}

export interface ArchiveEligibleResponse {
  items: ArchiveEligibleAssignment[];
}

export interface StudentLearningResponse {
  serverNow: string;
  studentId: string;
  courses: Course[];
  assignments: Assignment[];
  submissions: Submission[];
}

export interface AssignmentRosterSummary {
  studentCount: number;
  submittedCount: number;
  missingCount: number;
}

export interface AssignmentRosterPagination {
  page: number;
  pageSize: number;
  total: number;
  pageCount: number;
  hasNext: boolean;
  hasPrevious: boolean;
}

export interface AssignmentRosterItem {
  student: Student;
  submission: Submission | null;
}

export interface AssignmentRosterResponse {
  serverNow: string;
  assignment: Assignment;
  course: Course;
  classInfo: Class;
  summary: AssignmentRosterSummary;
  filters: {
    status: 'all' | 'submitted' | 'missing';
    search: string;
  };
  pagination: AssignmentRosterPagination;
  items: AssignmentRosterItem[];
}

export interface SubmittedFile {
  name: string;
  size: number;
  type: string;
  storageId?: string;
}

export interface Submission {
  id: string;
  assignmentId: string;
  studentId: string;
  files: SubmittedFile[];
  submittedAt: string;
  comment: string;
}

export interface AuthUser {
  id: string;
  role: Role;
  account: string;
  name: string;
  email: string;
  avatar?: string;
  emailVerified?: boolean;
  studentId?: string;
  classId?: string;
  school?: string;
  className?: string;
}

export type Page =
  | 'login'
  | 'users'
  | 'classes'
  | 'class-detail'
  | 'courses'
  | 'assignments'
  | 'archives'
  | 'my-assignments'
  | 'profile';

export interface PageDataState {
  status: 'idle' | 'loading' | 'ready' | 'error';
  error: string | null;
  refreshing: boolean;
  refreshError: string | null;
}

export type SessionStatus = 'checking' | 'authenticated' | 'anonymous' | 'error';

export const FILE_TYPE_OPTIONS = [
  { label: 'PDF', value: '.pdf' },
  { label: 'Word (.docx)', value: '.docx' },
  { label: 'Word (.doc)', value: '.doc' },
  { label: 'Excel (.xlsx)', value: '.xlsx' },
  { label: 'PPT (.pptx)', value: '.pptx' },
  { label: '图片 (.jpg)', value: '.jpg' },
  { label: '图片 (.png)', value: '.png' },
  { label: 'ZIP压缩包 (.zip)', value: '.zip' },
  { label: 'RAR压缩包 (.rar)', value: '.rar' },
  { label: '文本文件 (.txt)', value: '.txt' },
  { label: 'Python (.py)', value: '.py' },
  { label: 'Java (.java)', value: '.java' },
  { label: 'C (.c)', value: '.c' },
  { label: 'C++ (.cpp)', value: '.cpp' },
  { label: '所有文件 (*)', value: '*' },
];
