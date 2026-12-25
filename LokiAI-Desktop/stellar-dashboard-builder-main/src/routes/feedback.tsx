import { createFileRoute, Link, useNavigate } from "@tanstack/react-router";
import { useCallback, useEffect, useState, type FormEvent } from "react";
import {
  AlertCircle,
  ArrowLeft,
  CheckCircle2,
  Loader2,
  MessageSquarePlus,
  RefreshCw,
  Send,
} from "lucide-react";
import { cn } from "@/lib/utils";
import { backendUrl, getToken } from "@/lib/lokiai-api";

export const Route = createFileRoute("/feedback")({
  head: () => ({
    meta: [
      { title: "LokiAI — Feedback" },
      {
        name: "description",
        content: "Report a problem and answer follow-up questions from the SylvieAI team.",
      },
    ],
  }),
  component: FeedbackPage,
});

export type ReportRequestKind = "issue_report" | "change_request" | "question";

export interface ReportClarification {
  id: string;
  question: string;
  asked_at: string;
}

export interface ReportReply {
  clarificationId: string;
  question: string;
  askedAt: string;
  answerText: string;
  answeredAt: string;
}

export interface ReportView {
  id: string;
  requestKind: ReportRequestKind;
  userText: string;
  route: string;
  caseReference: string | null;
  status: string;
  clarification: ReportClarification | null;
  replies: ReportReply[];
  createdAt: string;
}

// SylvieAI credentials and request signing remain on the LokiAI backend.
const THREAD_POLL_INTERVAL_MS = 15000;

class ReportingApiError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ReportingApiError";
    this.status = status;
  }
}

function responseErrorMessage(payload: unknown): string | null {
  if (!payload || typeof payload !== "object") return null;
  const body = payload as { detail?: unknown; error?: unknown };
  if (typeof body.error === "string" && body.error.trim()) return body.error;
  if (typeof body.detail === "string" && body.detail.trim()) return body.detail;
  if (Array.isArray(body.detail)) {
    const messages = body.detail
      .map((item) => {
        if (typeof item === "string") return item;
        if (item && typeof item === "object" && "msg" in item) {
          const message = (item as { msg?: unknown }).msg;
          return typeof message === "string" ? message : "";
        }
        return "";
      })
      .filter(Boolean);
    if (messages.length) return messages.join(" ");
  }
  return null;
}

async function reportingApi<T>(
  path: string,
  options: { method?: "GET" | "POST"; body?: unknown } = {},
): Promise<T> {
  const token = getToken();
  if (!token) throw new ReportingApiError("Please sign in to use reporting.", 401);

  const headers: Record<string, string> = {
    Accept: "application/json",
    Authorization: `Bearer ${token}`,
  };
  if (options.body !== undefined) headers["Content-Type"] = "application/json";

  // Resolve the base for every request so runtime backend changes are honored.
  const backendOrigin = backendUrl().replace(/\/+$/, "");
  const requestPath = path.startsWith("/") ? path : `/${path}`;

  let response: Response;
  try {
    response = await fetch(`${backendOrigin}${requestPath}`, {
      method: options.method ?? "GET",
      headers,
      body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
    });
  } catch {
    throw new ReportingApiError(
      "Could not reach the LokiAI backend. Check your connection and try again.",
      0,
    );
  }

  const raw = await response.text();
  let payload: unknown = null;
  let validJson = raw.length === 0;
  if (raw) {
    try {
      payload = JSON.parse(raw);
      validJson = true;
    } catch {
      validJson = false;
    }
  }

  if (!response.ok) {
    const fallback =
      response.status === 401
        ? "Your session has expired. Please sign in again."
        : `Reporting request failed (HTTP ${response.status}).`;
    throw new ReportingApiError(
      responseErrorMessage(payload) ?? fallback,
      response.status,
    );
  }
  if (!validJson) {
    throw new ReportingApiError(
      "The LokiAI backend returned an unreadable reporting response.",
      response.status,
    );
  }
  return (raw ? payload : undefined) as T;
}

const CATEGORIES = [
  "Bug Report",
  "Feature Request",
  "UI / UX",
  "Performance",
  "Question",
  "Other",
] as const;

type Category = (typeof CATEGORIES)[number];

const REQUEST_KIND_BY_CATEGORY: Record<Category, ReportRequestKind> = {
  "Bug Report": "issue_report",
  "Feature Request": "change_request",
  "UI / UX": "issue_report",
  Performance: "issue_report",
  Question: "question",
  Other: "issue_report",
};

const REQUEST_KIND_LABELS: Record<ReportRequestKind, string> = {
  issue_report: "Issue report",
  change_request: "Change request",
  question: "Question",
};

function mergeReport(reports: ReportView[], incoming: ReportView): ReportView[] {
  const index = reports.findIndex((report) => report.id === incoming.id);
  if (index === -1) return [incoming, ...reports];
  const next = [...reports];
  next[index] = incoming;
  return next;
}

function formatTimestamp(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

function StatusBadge({ status }: { status: string }) {
  return (
    <span
      className={cn(
        "inline-flex items-center rounded-full border px-2 py-0.5 text-[10px] uppercase tracking-wider",
        status === "resolved" && "border-olive/50 bg-olive/10 text-olive-glow",
        status === "needs_clarification" &&
          "border-yellow-500/40 bg-yellow-500/10 text-yellow-500",
        status !== "resolved" &&
          status !== "needs_clarification" &&
          "border-border bg-secondary/40 text-muted-foreground",
      )}
    >
      {status.replace(/_/g, " ")}
    </span>
  );
}

function SylvieQuestion({ question, askedAt }: { question: string; askedAt: string }) {
  return (
    <div className="rounded-md border border-olive/25 bg-olive/5 px-3 py-2.5">
      <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2 text-[11px] uppercase tracking-wider text-olive-glow">
        <span>SylvieAI team</span>
        <time className="normal-case tracking-normal text-muted-foreground">
          {formatTimestamp(askedAt)}
        </time>
      </div>
      <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-foreground">
        {question}
      </p>
    </div>
  );
}

function FeedbackPage() {
  const navigate = useNavigate();
  const [category, setCategory] = useState<Category>("Bug Report");
  const [message, setMessage] = useState("");
  const [submittingReport, setSubmittingReport] = useState(false);
  const [submitError, setSubmitError] = useState("");
  const [submitNotice, setSubmitNotice] = useState("");
  const [reports, setReports] = useState<ReportView[]>([]);
  const [selectedReportId, setSelectedReportId] = useState<string | null>(null);
  const [loadingReports, setLoadingReports] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [syncingReport, setSyncingReport] = useState(false);
  const [syncError, setSyncError] = useState("");
  const [answer, setAnswer] = useState("");
  const [sendingReply, setSendingReply] = useState(false);
  const [replyError, setReplyError] = useState("");
  const [replyNotice, setReplyNotice] = useState("");

  useEffect(() => {
    if (!getToken()) navigate({ to: "/login" });
  }, [navigate]);

  const handleApiError = useCallback(
    (error: unknown): string => {
      if (error instanceof ReportingApiError && error.status === 401) {
        navigate({ to: "/login" });
        return "Your session has expired. Redirecting to sign in…";
      }
      return error instanceof Error ? error.message : String(error);
    },
    [navigate],
  );

  const loadReports = useCallback(async () => {
    if (!getToken()) return;
    setLoadingReports(true);
    try {
      const threads = await reportingApi<ReportView[]>("/api/sylvie/reports");
      setReports(threads);
      setSelectedReportId((current) => {
        if (current && threads.some((report) => report.id === current)) return current;
        return threads[0]?.id ?? null;
      });
      setLoadError("");
    } catch (error) {
      setLoadError(handleApiError(error));
    } finally {
      setLoadingReports(false);
    }
  }, [handleApiError]);

  useEffect(() => {
    void loadReports();
  }, [loadReports]);

  useEffect(() => {
    if (!selectedReportId) return;
    let disposed = false;
    let requestInFlight = false;

    const refresh = async () => {
      if (requestInFlight) return;
      requestInFlight = true;
      if (!disposed) setSyncingReport(true);
      try {
        const refreshed = await reportingApi<ReportView>(
          `/api/sylvie/reports/${encodeURIComponent(selectedReportId)}`,
        );
        if (disposed) return;
        setReports((current) => mergeReport(current, refreshed));
        setSyncError("");
      } catch (error) {
        if (!disposed) {
          setSyncError(`Could not refresh this thread: ${handleApiError(error)}`);
        }
      } finally {
        requestInFlight = false;
        if (!disposed) setSyncingReport(false);
      }
    };

    void refresh();
    const interval = window.setInterval(() => void refresh(), THREAD_POLL_INTERVAL_MS);
    return () => {
      disposed = true;
      window.clearInterval(interval);
    };
  }, [selectedReportId, handleApiError]);

  useEffect(() => {
    setAnswer("");
    setReplyError("");
    setReplyNotice("");
    setSyncError("");
  }, [selectedReportId]);

  const selectedReport = reports.find((report) => report.id === selectedReportId) ?? null;
  const reportText = message.trim();
  const reportTextValid = reportText.length >= 8 && reportText.length <= 10000;
  const answerText = answer.trim();
  const answerValid = answerText.length > 0 && answerText.length <= 4000;
  const currentClarification = selectedReport?.clarification ?? null;
  const currentReply = currentClarification
    ? selectedReport?.replies.find(
        (reply) => reply.clarificationId === currentClarification.id,
      )
    : undefined;

  const submitReport = async (event: FormEvent) => {
    event.preventDefault();
    if (!reportTextValid) {
      setSubmitError("Describe your report in 8 to 10000 characters.");
      return;
    }
    setSubmittingReport(true);
    setSubmitError("");
    setSubmitNotice("");
    try {
      const report = await reportingApi<ReportView>("/api/sylvie/reports", {
        method: "POST",
        body: {
          requestKind: REQUEST_KIND_BY_CATEGORY[category],
          userText: reportText,
          route: "/feedback",
        },
      });
      setReports((current) => mergeReport(current, report));
      setSelectedReportId(report.id);
      setMessage("");
      setSubmitNotice("Report delivered to SylvieAI. Your thread is ready.");
    } catch (error) {
      setSubmitError(handleApiError(error));
    } finally {
      setSubmittingReport(false);
    }
  };

  const sendReply = async (event: FormEvent) => {
    event.preventDefault();
    if (!selectedReport || !currentClarification || currentReply) return;
    if (!answerValid) {
      setReplyError("Enter an answer of at most 4000 characters.");
      return;
    }
    setSendingReply(true);
    setReplyError("");
    setReplyNotice("");
    try {
      const refreshed = await reportingApi<ReportView>(
        `/api/sylvie/reports/${encodeURIComponent(selectedReport.id)}/clarification-reply`,
        {
          method: "POST",
          body: { clarificationId: currentClarification.id, text: answerText },
        },
      );
      setReports((current) => mergeReport(current, refreshed));
      setAnswer("");
      setReplyNotice("Answer sent to SylvieAI.");
    } catch (error) {
      setReplyError(handleApiError(error));
    } finally {
      setSendingReply(false);
    }
  };

  return (
    <div className="flex h-screen flex-col bg-background text-foreground">
      <div className="flex items-center gap-2 border-b border-border bg-panel px-3 py-2 text-sm">
        <Link
          to="/"
          className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-muted-foreground hover:bg-accent hover:text-foreground"
        >
          <ArrowLeft className="h-3.5 w-3.5" /> Workspace
        </Link>
        <span className="text-muted-foreground/50">/</span>
        <span className="inline-flex items-center gap-1.5">
          <MessageSquarePlus className="h-3.5 w-3.5 text-olive-bright" /> Feedback
        </span>
      </div>

      <div className="flex-1 overflow-y-auto">
        <div className="mx-auto w-full max-w-6xl p-6">
          <div className="mb-6 max-w-2xl">
            <h1 className="mb-1 text-sm font-medium text-foreground">Report a problem</h1>
            <p className="text-xs leading-relaxed text-muted-foreground">
              Your report goes to the SylvieAI team. Their follow-up questions appear in the
              same thread, where you can answer without leaving LokiAI.
            </p>
          </div>

          <div className="grid items-start gap-6 lg:grid-cols-[minmax(0,25rem)_minmax(0,1fr)]">
            <div className="space-y-6">
              <section className="rounded-md border border-border bg-panel p-4">
                <form onSubmit={submitReport}>
                  <div className="mb-4">
                    <div className="mb-2 text-[11px] uppercase tracking-wider text-muted-foreground/70">
                      Category
                    </div>
                    <div className="flex flex-wrap gap-2">
                      {CATEGORIES.map((item) => (
                        <button
                          key={item}
                          type="button"
                          aria-pressed={category === item}
                          onClick={() => setCategory(item)}
                          className={cn(
                            "rounded-full border px-3 py-1 text-xs transition-colors",
                            category === item
                              ? "border-olive bg-olive/10 text-olive-glow"
                              : "border-border text-muted-foreground hover:border-olive/50 hover:text-foreground",
                          )}
                        >
                          {item}
                        </button>
                      ))}
                    </div>
                  </div>

                  <div className="mb-4">
                    <label
                      htmlFor="feedback-message"
                      className="mb-2 block text-[11px] uppercase tracking-wider text-muted-foreground/70"
                    >
                      Message
                    </label>
                    <textarea
                      id="feedback-message"
                      value={message}
                      onChange={(event) => setMessage(event.target.value)}
                      placeholder="Describe the issue, idea, or question in detail…"
                      rows={7}
                      maxLength={10000}
                      className="w-full resize-none rounded-md border border-border bg-background px-3 py-2 text-sm text-foreground placeholder:text-muted-foreground/50 focus:border-olive focus:outline-none"
                    />
                    <div className="mt-1 flex items-center justify-between gap-3 text-[10px] text-muted-foreground/50">
                      <span>
                        {reportText.length > 0 && reportText.length < 8
                          ? "At least 8 characters are required."
                          : "Include enough detail for the team to investigate."}
                      </span>
                      <span>{message.length} / 10000</span>
                    </div>
                  </div>

                  {submitError && (
                    <div
                      role="alert"
                      className="mb-4 flex items-start gap-2 rounded border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
                    >
                      <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                      <span>{submitError}</span>
                    </div>
                  )}
                  {submitNotice && (
                    <div
                      aria-live="polite"
                      className="mb-4 flex items-center gap-2 rounded border border-olive/30 bg-olive/10 px-3 py-2 text-xs text-olive-glow"
                    >
                      <CheckCircle2 className="h-3.5 w-3.5 shrink-0" />
                      {submitNotice}
                    </div>
                  )}

                  <button
                    id="feedback-submit-btn"
                    type="submit"
                    disabled={submittingReport || !reportTextValid}
                    className="inline-flex items-center gap-2 rounded bg-olive px-4 py-2 text-sm font-medium text-background hover:bg-olive-bright disabled:cursor-not-allowed disabled:opacity-40"
                  >
                    {submittingReport ? (
                      <>
                        <Loader2 className="h-3.5 w-3.5 animate-spin" /> Sending to SylvieAI…
                      </>
                    ) : (
                      <>
                        <MessageSquarePlus className="h-3.5 w-3.5" /> Submit report
                      </>
                    )}
                  </button>
                </form>
              </section>

              <section className="overflow-hidden rounded-md border border-border bg-panel">
                <div className="flex items-center justify-between border-b border-border px-3 py-2">
                  <h2 className="text-xs font-medium text-foreground">Your reports</h2>
                  <button
                    type="button"
                    onClick={() => void loadReports()}
                    disabled={loadingReports}
                    title="Refresh report list"
                    className="rounded p-1 text-muted-foreground hover:bg-accent hover:text-foreground disabled:opacity-40"
                  >
                    <RefreshCw
                      className={cn("h-3.5 w-3.5", loadingReports && "animate-spin")}
                    />
                  </button>
                </div>

                {loadError && (
                  <div
                    role="alert"
                    className="border-b border-border px-3 py-3 text-xs text-destructive"
                  >
                    <div className="flex items-start gap-2">
                      <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                      <span>{loadError}</span>
                    </div>
                    <button
                      type="button"
                      onClick={() => void loadReports()}
                      className="mt-2 text-[11px] text-foreground underline underline-offset-2"
                    >
                      Try again
                    </button>
                  </div>
                )}

                {loadingReports && reports.length === 0 ? (
                  <div className="flex items-center gap-2 px-3 py-5 text-xs text-muted-foreground">
                    <Loader2 className="h-3.5 w-3.5 animate-spin" /> Loading your reports…
                  </div>
                ) : reports.length === 0 && !loadError ? (
                  <p className="px-3 py-5 text-xs leading-relaxed text-muted-foreground">
                    No reports yet. Submitted reports and their SylvieAI follow-ups will stay
                    available here.
                  </p>
                ) : (
                  <div className="max-h-80 overflow-y-auto p-1.5">
                    {reports.map((report) => (
                      <button
                        key={report.id}
                        type="button"
                        onClick={() => setSelectedReportId(report.id)}
                        className={cn(
                          "mb-1 w-full rounded border px-3 py-2 text-left transition-colors last:mb-0",
                          selectedReportId === report.id
                            ? "border-olive/50 bg-olive/10"
                            : "border-transparent hover:border-border hover:bg-accent",
                        )}
                      >
                        <div className="mb-1.5 flex items-center justify-between gap-2">
                          <span className="text-[11px] text-foreground">
                            {REQUEST_KIND_LABELS[report.requestKind]}
                          </span>
                          <StatusBadge status={report.status} />
                        </div>
                        <p className="line-clamp-2 break-words text-xs leading-relaxed text-muted-foreground">
                          {report.userText}
                        </p>
                        <div className="mt-1.5 text-[10px] text-muted-foreground/60">
                          {formatTimestamp(report.createdAt)}
                        </div>
                      </button>
                    ))}
                  </div>
                )}
              </section>
            </div>

            <section className="min-h-[26rem] overflow-hidden rounded-md border border-border bg-panel">
              {selectedReport ? (
                <>
                  <div className="border-b border-border px-4 py-3">
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="text-sm font-medium text-foreground">Report thread</h2>
                      <StatusBadge status={selectedReport.status} />
                      <span className="ml-auto inline-flex items-center gap-1.5 text-[10px] text-muted-foreground">
                        {syncingReport && <Loader2 className="h-3 w-3 animate-spin" />}
                        {syncingReport ? "Syncing with SylvieAI" : "Synced with SylvieAI"}
                      </span>
                    </div>
                    <div className="mt-1.5 space-y-0.5 text-[11px] text-muted-foreground">
                      <div>
                        Case reference:{" "}
                        <span className="font-mono text-foreground/80">
                          {selectedReport.caseReference ?? "Pending"}
                        </span>
                      </div>
                      <div>
                        Submitted {formatTimestamp(selectedReport.createdAt)} from{" "}
                        {selectedReport.route}
                      </div>
                    </div>
                  </div>

                  {syncError && (
                    <div
                      role="alert"
                      className="flex items-start gap-2 border-b border-destructive/30 bg-destructive/10 px-4 py-2 text-xs text-destructive"
                    >
                      <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                      <span>{syncError}</span>
                    </div>
                  )}

                  <div className="space-y-5 p-4">
                    <div>
                      <div className="mb-1.5 text-[11px] uppercase tracking-wider text-muted-foreground">
                        Your report
                      </div>
                      <p className="whitespace-pre-wrap break-words rounded-md border border-border bg-background px-3 py-2.5 text-sm leading-relaxed text-foreground">
                        {selectedReport.userText}
                      </p>
                    </div>

                    {selectedReport.replies.map((reply) => (
                      <div key={reply.clarificationId} className="space-y-3">
                        <SylvieQuestion question={reply.question} askedAt={reply.askedAt} />
                        <div className="ml-4 rounded-md border border-border bg-background px-3 py-2.5">
                          <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2 text-[11px] uppercase tracking-wider text-muted-foreground">
                            <span>You</span>
                            <time className="normal-case tracking-normal text-muted-foreground/70">
                              {formatTimestamp(reply.answeredAt)}
                            </time>
                          </div>
                          <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-foreground">
                            {reply.answerText}
                          </p>
                        </div>
                      </div>
                    ))}

                    {currentClarification && !currentReply && (
                      <div className="space-y-3">
                        <SylvieQuestion
                          question={currentClarification.question}
                          askedAt={currentClarification.asked_at}
                        />
                        <form onSubmit={sendReply} className="ml-4">
                          <label
                            htmlFor="clarification-answer"
                            className="mb-2 block text-[11px] uppercase tracking-wider text-muted-foreground"
                          >
                            Your answer
                          </label>
                          <textarea
                            id="clarification-answer"
                            value={answer}
                            onChange={(event) => setAnswer(event.target.value)}
                            rows={4}
                            maxLength={4000}
                            placeholder="Answer the SylvieAI team’s question…"
                            className="w-full resize-none rounded-md border border-border bg-background px-3 py-2 text-sm text-foreground placeholder:text-muted-foreground/50 focus:border-olive focus:outline-none"
                          />
                          <div className="mt-1 text-right text-[10px] text-muted-foreground/50">
                            {answer.length} / 4000
                          </div>
                          {replyError && (
                            <div
                              role="alert"
                              className="mt-3 flex items-start gap-2 rounded border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
                            >
                              <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                              <span>{replyError}</span>
                            </div>
                          )}
                          <button
                            type="submit"
                            disabled={sendingReply || !answerValid}
                            className="mt-3 inline-flex items-center gap-2 rounded bg-olive px-3 py-1.5 text-xs font-medium text-background hover:bg-olive-bright disabled:cursor-not-allowed disabled:opacity-40"
                          >
                            {sendingReply ? (
                              <>
                                <Loader2 className="h-3.5 w-3.5 animate-spin" /> Sending answer…
                              </>
                            ) : (
                              <>
                                <Send className="h-3.5 w-3.5" /> Send answer
                              </>
                            )}
                          </button>
                        </form>
                      </div>
                    )}

                    {replyNotice && (
                      <div
                        aria-live="polite"
                        className="flex items-center gap-2 rounded border border-olive/30 bg-olive/10 px-3 py-2 text-xs text-olive-glow"
                      >
                        <CheckCircle2 className="h-3.5 w-3.5 shrink-0" />
                        {replyNotice}
                      </div>
                    )}

                    {!currentClarification && selectedReport.replies.length === 0 && (
                      <div className="rounded border border-border bg-background/50 px-3 py-4 text-center text-xs leading-relaxed text-muted-foreground">
                        No follow-up question from SylvieAI yet. This thread refreshes
                        automatically when the team responds.
                      </div>
                    )}
                  </div>
                </>
              ) : (
                <div className="grid min-h-[26rem] place-items-center px-8 text-center">
                  <div>
                    <MessageSquarePlus className="mx-auto mb-3 h-7 w-7 text-olive-bright" />
                    <p className="text-sm text-foreground">
                      {reports.length > 0
                        ? "Select a report thread"
                        : "Start a SylvieAI report thread"}
                    </p>
                    <p className="mx-auto mt-1 max-w-xs text-xs leading-relaxed text-muted-foreground">
                      {reports.length > 0
                        ? "Choose one of your reports to read team questions and send answers."
                        : "Submit the form and return here for the team’s actual follow-up questions."}
                    </p>
                  </div>
                </div>
              )}
            </section>
          </div>
        </div>
      </div>
    </div>
  );
}
