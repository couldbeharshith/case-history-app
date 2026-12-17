const formats = new Map(Object.entries({
  pdf: "application/pdf",
  png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", webp: "image/webp",
  txt: "text/plain", md: "text/markdown", csv: "text/csv", json: "application/json",
  html: "text/html", xml: "application/xml", rtf: "application/rtf",
  odt: "application/vnd.oasis.opendocument.text", tsv: "text/tab-separated-values",
  py: "text/x-python", ts: "text/typescript", js: "text/javascript", css: "text/css",
  yaml: "text/yaml", yml: "text/yaml", sql: "text/x-sql",
  doc: "application/msword", xls: "application/vnd.ms-excel", ppt: "application/vnd.ms-powerpoint",
  docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  xlsx: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  pptx: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}));

export const maxUpload = 10 * 1024 * 1024;

export function uploadError(files: File[]) {
  if (files.length > 10 || files.reduce((total, file) => total + file.size, 0) > maxUpload)
    return "Attach up to 10 files totaling 10 MiB per message.";
  if (files.some(file => file.name.length > 255)) return "Shorten filenames to 255 characters or fewer.";
}

export function describeFile(file: File) {
  const extension = file.name.split(".").pop()?.toLowerCase();
  const format = file.size && extension && file.name.includes(".") && formats.get(extension);
  return { name: file.name, size: file.size, media_type: format || "application/octet-stream" };
}
