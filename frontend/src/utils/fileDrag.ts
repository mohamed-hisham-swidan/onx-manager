const INTERNAL_FILE_DRAG_TYPE = "application/x-onx-file-download";

export function setFileDownloadDragData(dataTransfer: DataTransfer, filename: string, url: string): void {
  dataTransfer.effectAllowed = "copy";
  dataTransfer.setData("DownloadURL", `application/octet-stream:${encodeURIComponent(filename)}:${url}`);
  dataTransfer.setData(INTERNAL_FILE_DRAG_TYPE, "1");
}

export function hasUploadFilePayload(dataTransfer: DataTransfer | null | undefined): boolean {
  if (!dataTransfer || dataTransfer.types?.includes(INTERNAL_FILE_DRAG_TYPE)) return false;
  return Boolean(dataTransfer.files?.length || dataTransfer.types?.includes("Files"));
}
