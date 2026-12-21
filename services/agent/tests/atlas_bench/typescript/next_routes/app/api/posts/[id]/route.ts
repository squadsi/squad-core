export const GET = async (_req: Request, { params }: { params: { id: string } }) => Response.json({ id: params.id });

export async function DELETE() {
  return new Response(null, { status: 204 });
}
