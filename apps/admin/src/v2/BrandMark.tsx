/** SquadCode mark (brand v2.0 "Slot · Prompt"): chat bubble whose two lanes carve an S, led by a ">" prompt.
 *  Source: ~/projects/squadcode-brand/final/logo/squadcode-mark-light.svg. Colour comes from CSS (currentColor). */
export function BrandMark({ size = 28, title = "squad-core" }: { size?: number; title?: string }) {
  return (
    <svg width={size} height={size} viewBox="0 0 256 256" role="img" aria-label={title} fill="currentColor">
      <path d="M114 20H142C179.25 20 206.5 36 219.5 64H121.5V93H227.25C227.75 97.25 228 101.5 228 106V118C228 171.25 195.25 204 142 204H78.5L28 238V160H134C142 160 148.5 153.5 148.5 145.5C148.5 137.5 142 131 134 131H28V106C28 52.75 60.75 20 114 20ZM65.5 54.5 91 78.5 65.5 102.5H85.5L111 78.5L85.5 54.5Z" />
    </svg>
  );
}
