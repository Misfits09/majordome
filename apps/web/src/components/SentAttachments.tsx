"use client";

import React, { useState } from "react";
import { FileText } from "lucide-react";
import { openAttachment } from "../lib/attachmentDownload";
import type { AttachmentInfo } from "../types/mission";

const CHIP =
  "inline-flex items-center gap-1.5 px-2 py-1 rounded-lg border border-surface-border bg-surface/60 text-[12px] font-mono text-neutral-700 dark:text-neutral-300";

function Face({ file }: { file: AttachmentInfo }) {
  return (
    <>
      {file.preview ? (
        // eslint-disable-next-line @next/next/no-img-element
        <img src={file.preview} alt="" className="w-5 h-5 rounded object-cover border border-surface-border" />
      ) : (
        <FileText className="w-3.5 h-3.5 text-neutral-500" aria-hidden="true" />
      )}
      <span className="max-w-[150px] truncate" title={file.name}>{file.name}</span>
    </>
  );
}

/** The files sent with a message, each opened by clicking its name. */
export const SentAttachments: React.FC<{ sessionId: string | null; files: AttachmentInfo[] }> = ({ sessionId, files }) => {
  const [failed, setFailed] = useState<string | null>(null);

  const open = async (file: AttachmentInfo) => {
    setFailed(null);
    if (sessionId && !(await openAttachment(sessionId, file.attachmentId, file.name))) setFailed(file.name);
  };

  return (
    <div data-testid="user-attachments" className="mt-2 flex flex-wrap gap-1.5">
      {files.map((file, index) =>
        // A file another conversation holds (an older fork) is only named.
        sessionId && file.attachmentId ? (
          <button
            key={file.attachmentId}
            type="button"
            aria-label={`Download ${file.name}`}
            onClick={() => void open(file)}
            className={`${CHIP} cursor-pointer hover:border-brand/60`}
          >
            <Face file={file} />
          </button>
        ) : (
          <span key={index} className={CHIP}>
            <Face file={file} />
          </span>
        )
      )}
      {failed && (
        <p role="alert" className="w-full text-[12px] text-rose-700 dark:text-rose-300">
          {failed} could not be opened: it may have expired or been deleted.
        </p>
      )}
    </div>
  );
};
