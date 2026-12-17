import { BACKEND_URL } from "../../../../../../lib/backend-stream";
import { getChat } from "../../../../../../lib/storage";

export async function GET(request: Request, { params }: { params: Promise<{ id: string; fileId: string }> }) {
  const { id, fileId } = await params;
  const file = getChat(id)?.messages.flatMap(message => message.attachments ?? [])
    .find(attachment => attachment.id === fileId);
  if (!file) return new Response(null, { status: 404 });
  const upstream = await fetch(`${BACKEND_URL}/chat/${id}/files/${fileId}`, { signal: request.signal });
  if (!upstream.ok) return new Response(null, { status: upstream.status });
  return new Response(upstream.body, {
    headers: {
      "Content-Type": "application/octet-stream",
      "Content-Disposition": `attachment; filename*=UTF-8''${encodeURIComponent(file.name).replaceAll("'", "%27")}`,
      "X-Content-Type-Options": "nosniff",
      "Cache-Control": "no-store",
    },
  });
}
