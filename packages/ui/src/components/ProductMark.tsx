import BrandMark from "@/components/BrandMark";
import { headerMark } from "@/lib/brandIcon";
import { DEFAULT_PRODUCT_NAME } from "@/lib/productName";

/** The mark beside the product's name (lib/brandIcon.ts, headerMark). */
export default function ProductMark({ product, brandIconUrl }: { product: string; brandIconUrl: string | null }) {
  const mark = headerMark(brandIconUrl, product, DEFAULT_PRODUCT_NAME);
  if (mark === "none") return null;
  return (
    <span className="flex-shrink-0">
      {mark === "brand" && brandIconUrl ? (
        // eslint-disable-next-line @next/next/no-img-element -- the deployment's own SVG, served as is
        <img src={brandIconUrl} alt="" aria-hidden className="w-7 h-7 object-contain" />
      ) : (
        <BrandMark size="sm" />
      )}
    </span>
  );
}
