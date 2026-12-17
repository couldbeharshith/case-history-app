import { randomUUID } from "node:crypto";
import { describeFile, maxUpload, uploadError } from "../../../../../lib/attachments";
import { BACKEND_URL, relayCaseStream } from "../../../../../lib/backend-stream";
import { getChat, saveChat } from "../../../../../lib/storage";

export async function POST(request: Request, { params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const existing = getChat(id);
  if (!existing) return Response.json({ error: "Chat not found." }, { status: 404 });
  if (!existing.messages.some(message => message.role === "assistant"))
    return Response.json({ error: "Wait for the summary first." }, { status: 409 });

  const multipart = request.headers.get("content-type")?.startsWith("multipart/form-data");
  if (Number(request.headers.get("content-length")) > maxUpload + 65536)
    return Response.json({ error: "Upload exceeds 10 MiB." }, { status: 413 });
  const form = multipart ? await request.formData().catch(() => null) : null;
  const value = multipart ? form?.get("question") : (await request.json().catch(() => null))?.question;
  const files = form?.getAll("files").filter((entry): entry is File => typeof entry !== "string") ?? [];
  const error = uploadError(files);
  if (error) return Response.json({ error }, { status: 413 });
  const question = typeof value === "string" ? value.trim() : "";
  if (!question) return Response.json({ error: "Enter a question." }, { status: 400 });
  const attachments = files.map(file => ({ ...describeFile(file), id: randomUUID() }));
  const uploads = await Promise.all(files.map(async (file, index) => ({
    ...attachments[index], data: Buffer.from(await file.arrayBuffer()).toString("base64"),
  })));

  return relayCaseStream(
    `${BACKEND_URL}/chat`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chat_id: id, question, attachments: uploads }),
      signal: request.signal,
    },
    (answer) => {
      const chat = getChat(id);
      if (!chat) return;
      const timestamp = Date.now();
      chat.messages.push(
        { role: "user", content: question, timestamp, attachments },
        { role: "assistant", content: answer, timestamp },
      );
      chat.updated_at = timestamp;
      saveChat(chat);
    },
  );
}
