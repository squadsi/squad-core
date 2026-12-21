import { cookies } from "next/headers";
import { Noto_Sans_Arabic } from "next/font/google";
import "@/ui/tokens.css";
import "@/ui/ops.css";
import { V2Provider } from "@/v2/context";
import { Shell } from "@/v2/Shell";
import { dirFor, langFrom } from "@/v2/i18n";

const arabic = Noto_Sans_Arabic({ subsets: ["arabic"], variable: "--font-arabic", display: "swap", weight: ["400", "600"] });

export const dynamic = "force-dynamic";

export default async function V2Layout({ children }: { children: React.ReactNode }) {
  const lang = langFrom((await cookies()).get("ops_lang")?.value);
  return (
    <div className={`ov2 ${arabic.variable}`} dir={dirFor(lang)} lang={lang}>
      <V2Provider lang={lang}>
        <Shell>{children}</Shell>
      </V2Provider>
    </div>
  );
}
