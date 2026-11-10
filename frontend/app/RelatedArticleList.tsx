import type { RelatedArticle } from "./relatedArticles";

type RelatedArticlesProps = {
  articles: RelatedArticle[];
};

export function RelatedArticleList({ articles }: RelatedArticlesProps) {
  if (articles.length === 0) return null;

  return (
    <section className="mt-10 border-t border-slate-200 pt-8" aria-labelledby="related-articles-title">
      <h2 id="related-articles-title" className="text-xl font-semibold text-slate-950">
        함께 읽을 자료
      </h2>
      <div className="mt-4 grid gap-4 sm:grid-cols-2">
        {articles.map((article) => (
          <article key={article.path} className="rounded-lg border border-slate-200 bg-white p-4">
            <p className="text-xs font-medium text-slate-500">
              {article.kind === "guide" ? "가이드" : "공시 검증 사례"}
            </p>
            <h3 className="mt-2 text-base font-semibold leading-6 text-slate-950">
              <a href={article.path} className="hover:text-blue-700 hover:underline">
                {article.title}
              </a>
            </h3>
            <p className="mt-2 text-sm leading-6 text-slate-600">{article.description}</p>
          </article>
        ))}
      </div>
    </section>
  );
}
