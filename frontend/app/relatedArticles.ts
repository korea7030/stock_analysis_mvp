import { caseStudies, caseStudyPath } from "./case-studies/caseStudyData";
import { guideArticles, guidePath } from "./guides/guideData";

export type ArticleKind = "case-study" | "guide";

export type RelatedArticle = {
  kind: ArticleKind;
  path: string;
  slug: string;
  title: string;
  description: string;
};

const guides: RelatedArticle[] = guideArticles.map((article) => ({
  kind: "guide",
  path: guidePath(article.slug),
  slug: article.slug,
  title: article.title,
  description: article.description,
}));

const studies: RelatedArticle[] = caseStudies.map((study) => ({
  kind: "case-study",
  path: caseStudyPath(study.slug),
  slug: study.slug,
  title: study.title,
  description: study.description,
}));

function rotateAfter(items: RelatedArticle[], index: number) {
  return [...items.slice(index + 1), ...items.slice(0, index)];
}

export function getRelatedArticles(
  kind: ArticleKind,
  slug: string,
  requestedLimit = 3,
): RelatedArticle[] {
  const primary = kind === "guide" ? guides : studies;
  const secondary = kind === "guide" ? studies : guides;
  const currentIndex = primary.findIndex((article) => article.slug === slug);
  const limit = Number.isFinite(requestedLimit)
    ? Math.min(Math.max(Math.floor(requestedLimit), 0), 3)
    : 0;

  if (currentIndex < 0 || limit === 0) return [];

  return [...rotateAfter(primary, currentIndex), ...secondary].slice(0, limit);
}
