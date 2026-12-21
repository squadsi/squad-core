import { PrismaClient } from "@prisma/client";
import { Pool } from "pg";

export const db = new PrismaClient();
export const pool = new Pool();
