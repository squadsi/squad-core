import type { NextApiRequest, NextApiResponse } from "next";
import { pool } from "../../lib/db";

export default async function handler(req: NextApiRequest, res: NextApiResponse) {
  const r = await pool.query(`SELECT count(*) FROM order_lines WHERE created_at > now() - interval '1 day'`);
  res.status(200).json({ count: r.rows[0].count });
}
