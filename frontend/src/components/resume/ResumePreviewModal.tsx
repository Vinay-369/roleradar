import React, { useState, useEffect, useRef, useCallback } from "react";
import { createPortal } from "react-dom";
import {
  Eye,
  X,
  Download,
  ExternalLink,
  RefreshCw,
  Layers,
  ShieldCheck,
  AlertCircle,
  Maximize2,
  Minimize2,
  ArrowUp,
  ZoomIn,
  ZoomOut,
} from "lucide-react";

interface ResumePreviewModalProps {
  versionId: string;
  company?: string;
  jobTitle?: string;
  initialTemplate?: string;
  onTemplateChange?: (template: string) => void;
  triggerButton?: React.ReactNode;
  isOpen?: boolean;
  onClose?: () => void;
}

const TEMPLATES = [
  { id: "modern", label: "Modern Teal" },
  { id: "classic", label: "Classic ATS" },
  { id: "executive", label: "Executive" },
  { id: "harvard", label: "Harvard Academic" },
];

export function ResumePreviewModal({
  versionId,
  company = "Company",
  jobTitle = "Tailored Resume",
  initialTemplate = "modern",
  onTemplateChange,
  triggerButton,
  isOpen,
  onClose,
}: ResumePreviewModalProps) {
  const [internalOpen, setInternalOpen] = useState(false);
  const [template, setTemplate] = useState(initialTemplate);
  const [pdfUrl, setPdfUrl] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [isFinalizedPreview, setIsFinalizedPreview] = useState<boolean | null>(null);
  const [excludedChangeIds, setExcludedChangeIds] = useState<string[]>([]);
  const [isMaximized, setIsMaximized] = useState(false);
  // Default to 'width' so the resume extends to full readable length and width
  const [fitMode, setFitMode] = useState<"width" | "fit" | "actual">("width");
  const [iframeKey, setIframeKey] = useState(0);
  const viewerContainerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setTemplate(initialTemplate);
  }, [initialTemplate]);

  const open = isOpen !== undefined ? isOpen : internalOpen;
  const setOpen = useCallback((val: boolean) => {
    setInternalOpen(val);
    if (!val && onClose) onClose();
  }, [onClose]);

  // Lock background scroll when modal is open so screen stays locked to viewer
  useEffect(() => {
    if (open) {
      const originalOverflow = document.body.style.overflow;
      document.body.style.overflow = "hidden";
      return () => {
        document.body.style.overflow = originalOverflow;
      };
    }
  }, [open]);

  // Keyboard shortcut: Escape to close / unmaximize
  useEffect(() => {
    if (!open) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        if (isMaximized) {
          setIsMaximized(false);
        } else {
          setOpen(false);
        }
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [open, isMaximized, setOpen]);

  const [retry, setRetry] = useState(0);
  useEffect(() => {
    if (!open || !versionId) return;
    const controller = new AbortController();
    const { signal } = controller;
    let url: string | undefined;

    async function loadPdf() {
      setPdfUrl(null);
      setIsLoading(true);
      setError(null);
      setIsFinalizedPreview(null);
      setExcludedChangeIds([]);
      try {
        const token = localStorage.getItem("roleradar_token") || sessionStorage.getItem("roleradar_token");
        const res = await fetch(`/api/tailoring/${versionId}/preview/pdf?template=${encodeURIComponent(template)}`, {
          signal,
          headers: token ? { Authorization: `Bearer ${token}` } : {},
        });
        if (!res.ok) {
          const body = await res.json().catch(() => null);
          throw new Error(body?.detail || `Failed to generate preview (${res.status} ${res.statusText})`);
        }
        const blob = await res.blob();
        if (signal.aborted) return;
        setIsFinalizedPreview(res.headers.get("X-Resume-Finalized") === "true");
        setExcludedChangeIds(
          (res.headers.get("X-Resume-Excluded-Changes") || "")
            .split(",")
            .map((changeId) => changeId.trim())
            .filter(Boolean),
        );
        url = URL.createObjectURL(blob);
        setPdfUrl(url);
        setIframeKey((prev) => prev + 1);
        if (viewerContainerRef.current) viewerContainerRef.current.scrollTop = 0;
      } catch (err) {
        if (!signal.aborted) setError(err instanceof Error ? err.message : "Could not load resume PDF preview.");
      } finally {
        if (!signal.aborted) setIsLoading(false);
      }
    }

    void loadPdf();
    return () => {
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [open, versionId, template, retry]);

  const handleDownload = () => {
    if (!pdfUrl) return;
    const a = document.createElement("a");
    a.href = pdfUrl;
    const prefix = isFinalizedPreview ? "resume" : "DRAFT_preview";
    a.download = `${prefix}_${company.replace(/\s+/g, "_")}_${template}.pdf`;
    document.body.appendChild(a);
    a.click();
    a.remove();
  };

  const handleOpenNewTab = () => {
    if (!pdfUrl) return;
    window.open(pdfUrl, "_blank");
  };

  const handleScrollToTop = () => {
    if (viewerContainerRef.current) {
      viewerContainerRef.current.scrollTop = 0;
    }
    setIframeKey((prev) => prev + 1);
  };

  const getPdfSrc = () => {
    if (!pdfUrl) return "";
    let viewParam = "view=FitH&zoom=page-width";
    if (fitMode === "fit") viewParam = "view=Fit";
    else if (fitMode === "width") viewParam = "view=FitH&zoom=page-width";
    else if (fitMode === "actual") viewParam = "zoom=100";
    return `${pdfUrl}#toolbar=0&navpanes=0&${viewParam}&page=1`;
  };

  const modalContent = (
    <div
      className="fixed inset-0 z-[9999] flex items-center justify-center bg-black/85 backdrop-blur-xs animate-fade-in p-1 sm:p-3"
      onClick={() => setOpen(false)}
    >
      <div
        className={`w-full bg-white border border-ink-100 shadow-2xl flex flex-col overflow-hidden animate-fade-in-up transition-all duration-200 ${
          isMaximized
            ? "h-full w-full rounded-none max-w-none border-none"
            : "max-w-[98vw] xl:max-w-7xl h-[96vh] rounded-2xl"
        }`}
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="flex flex-col lg:flex-row lg:items-center justify-between px-4 sm:px-6 py-2.5 border-b border-ink-100 bg-ink-50/90 gap-2 shrink-0">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="w-8 h-8 rounded-lg bg-signal-500/10 flex items-center justify-center text-signal-600 shrink-0">
              <Eye size={18} />
            </div>
            <div className="min-w-0">
              <h3 className="font-display text-sm sm:text-base font-bold text-ink-950 truncate flex items-center gap-2">
                Resume Live Preview
                {isFinalizedPreview === false && (
                  <span className="text-[10px] font-bold text-amber-800 bg-amber-100 border border-amber-300 px-2 py-0.5 rounded-full shrink-0">
                    DRAFT • NOT FINALIZED
                  </span>
                )}
                <span className="text-[11px] font-medium text-ink-600 bg-white border border-ink-200 px-2 py-0.5 rounded-full truncate">
                  {jobTitle} • {company}
                </span>
              </h3>
              <p className="text-[11px] text-ink-500 flex items-center gap-1">
                <ShieldCheck size={12} className="text-signal-600" />
                {isFinalizedPreview === false
                  ? "Draft preview • Truth Guard validated candidate evidence"
                  : isFinalizedPreview
                    ? "Finalized resume • export integrity verified"
                    : "Checking resume finalization status..."}
              </p>
              {isFinalizedPreview === false && excludedChangeIds.length > 0 && (
                <p className="text-[11px] text-amber-800 flex items-center gap-1" role="status">
                  <AlertCircle size={12} />
                  {excludedChangeIds.length} approved edit(s) were excluded by source validation. Review their evidence and status before finalizing.
                </p>
              )}
            </div>
          </div>

          {/* Template Switcher, View Modes & Actions */}
          <div className="flex items-center gap-2 flex-wrap justify-between lg:justify-end">
            {/* Template switcher */}
            <div className="flex rounded-lg border border-ink-200 bg-white p-0.5 text-xs">
              {TEMPLATES.map((t) => (
                <button
                  key={t.id}
                  onClick={() => {
                    setTemplate(t.id);
                    onTemplateChange?.(t.id);
                  }}
                  className={`px-2.5 py-1 rounded-md text-[11px] font-semibold transition-all ${
                    template === t.id
                      ? "bg-ink-950 text-white shadow-2xs"
                      : "text-ink-600 hover:text-ink-900 hover:bg-ink-50"
                  }`}
                >
                  {t.label}
                </button>
              ))}
            </div>

            <div className="h-5 w-px bg-ink-200 hidden sm:block" />

            {/* Fit Mode Switcher */}
            <div className="flex items-center rounded-lg border border-ink-200 bg-white p-0.5 text-[11px]">
              <button
                type="button"
                onClick={() => {
                  setFitMode("width");
                  setIframeKey((prev) => prev + 1);
                }}
                title="Fit Width: clearly legible full-width reading view"
                className={`px-2.5 py-1 rounded font-semibold transition-all flex items-center gap-1 ${
                  fitMode === "width"
                    ? "bg-signal-600 text-white font-bold shadow-2xs"
                    : "text-ink-600 hover:text-ink-900 hover:bg-ink-50"
                }`}
              >
                <ZoomIn size={12} />
                Fit Width (Readable)
              </button>
              <button
                type="button"
                onClick={() => {
                  setFitMode("fit");
                  setIframeKey((prev) => prev + 1);
                }}
                title="Fit Page: see whole page boundary"
                className={`px-2 py-1 rounded font-medium transition-all flex items-center gap-1 ${
                  fitMode === "fit"
                    ? "bg-signal-600 text-white font-bold shadow-2xs"
                    : "text-ink-600 hover:text-ink-900 hover:bg-ink-50"
                }`}
              >
                <ZoomOut size={12} />
                Fit Page
              </button>
              <button
                type="button"
                onClick={() => {
                  setFitMode("actual");
                  setIframeKey((prev) => prev + 1);
                }}
                title="100% Actual Scale"
                className={`px-2 py-1 rounded font-medium transition-all ${
                  fitMode === "actual"
                    ? "bg-signal-600 text-white font-bold shadow-2xs"
                    : "text-ink-600 hover:text-ink-900 hover:bg-ink-50"
                }`}
              >
                100%
              </button>
            </div>

            {/* Jump to top */}
            <button
              type="button"
              onClick={handleScrollToTop}
              title="Jump to top of page"
              className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border border-ink-200 bg-white text-ink-700 hover:bg-ink-50 text-[11px] font-semibold transition-colors"
            >
              <ArrowUp size={13} />
              <span className="hidden sm:inline">Top</span>
            </button>

            {/* Maximize / Fullscreen toggle */}
            <button
              type="button"
              onClick={() => setIsMaximized((prev) => !prev)}
              title={isMaximized ? "Restore window size" : "Maximize to full screen"}
              className="p-1.5 rounded-lg border border-ink-200 bg-white text-ink-700 hover:bg-ink-50 transition-colors"
            >
              {isMaximized ? <Minimize2 size={15} /> : <Maximize2 size={15} />}
            </button>

            {/* Open in new tab */}
            <button
              type="button"
              onClick={handleOpenNewTab}
              disabled={!pdfUrl || isLoading}
              title="Open PDF in new tab"
              className="p-1.5 rounded-lg border border-ink-200 bg-white text-ink-700 hover:bg-ink-50 transition-colors disabled:opacity-50"
            >
              <ExternalLink size={15} />
            </button>

            {/* Download */}
            <button
              type="button"
              onClick={handleDownload}
              disabled={!pdfUrl || isLoading}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-signal-600 hover:bg-signal-700 text-white text-xs font-semibold shadow-xs transition-colors disabled:opacity-50"
            >
              <Download size={13} />
              <span>Download</span>
            </button>

            {/* Close */}
            <button
              type="button"
              onClick={() => setOpen(false)}
              className="p-1.5 rounded-lg text-ink-400 hover:text-ink-900 hover:bg-ink-100 transition-colors"
              aria-label="Close preview modal"
            >
              <X size={18} />
            </button>
          </div>
        </div>

        {/* Viewer Content - Expansive Full Area */}
        <div
          ref={viewerContainerRef}
          className="flex-1 bg-ink-950/95 relative overflow-y-auto overflow-x-hidden flex items-start justify-center p-2 sm:p-4"
        >
          {isLoading && (
            <div className="absolute inset-0 z-10 bg-white/85 backdrop-blur-2xs flex flex-col items-center justify-center gap-3">
              <RefreshCw className="w-8 h-8 text-signal-600 animate-spin" />
              <p className="text-xs font-semibold text-ink-800">Rendering {template} template PDF…</p>
            </div>
          )}

          {error ? (
            <div className="p-6 max-w-md bg-white rounded-xl border border-alert-200 text-center shadow-xs my-auto">
              <AlertCircle className="w-8 h-8 text-alert-600 mx-auto mb-2" />
              <h4 className="text-sm font-bold text-ink-900">Preview Error</h4>
              <p className="text-xs text-ink-500 mt-1 mb-3">{error}</p>
              <button
                type="button"
                onClick={() => setRetry((value) => value + 1)}
                className="px-3.5 py-1.5 rounded-lg bg-ink-950 text-white text-xs font-semibold"
              >
                Retry Render
              </button>
            </div>
          ) : pdfUrl ? (
            <div
              className={`transition-all duration-200 flex justify-center w-full h-full ${
                fitMode === "fit" ? "max-w-3xl" : "max-w-5xl"
              }`}
            >
              <iframe
                key={iframeKey}
                src={getPdfSrc()}
                title="Resume PDF Preview"
                className="w-full h-full rounded-lg bg-white shadow-2xl border border-ink-700/60"
              />
            </div>
          ) : null}
        </div>

        {/* Footer Status */}
        <div className="px-5 py-2 bg-white border-t border-ink-100 flex items-center justify-between text-xs text-ink-500 shrink-0">
          <span className="flex items-center gap-1.5 text-[11px]">
            <Layers size={13} className="text-ink-400" />
            Template: <strong className="text-ink-800">{TEMPLATES.find((t) => t.id === template)?.label}</strong>
            <span className="text-ink-300">|</span>
            Mode: <strong className="text-ink-800">{fitMode === "fit" ? "Fit Page (Whole Page Overview)" : fitMode === "width" ? "Fit Width (Crisp Reading Text)" : "100% Actual Scale"}</strong>
          </span>
          <span className="text-[11px] text-ink-400 hidden sm:inline">
            Press <kbd className="px-1 py-0.5 rounded bg-ink-100 border border-ink-200 text-[10px] font-mono">Esc</kbd> to exit full screen or close
          </span>
        </div>
      </div>
    </div>
  );

  return (
    <>
      {triggerButton && (
        <div onClick={() => setOpen(true)} className="inline-block cursor-pointer">
          {triggerButton}
        </div>
      )}
      {!triggerButton && isOpen === undefined && (
        <button
          type="button"
          onClick={() => setOpen(true)}
          className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-ink-200 bg-white hover:bg-ink-50 text-ink-800 text-xs font-semibold shadow-2xs transition-all hover:border-signal-500"
        >
          <Eye size={14} className="text-signal-600" />
          <span>Preview PDF</span>
        </button>
      )}

      {open && createPortal(modalContent, document.body)}
    </>
  );
}

export default ResumePreviewModal;
