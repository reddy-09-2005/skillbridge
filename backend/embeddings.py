"""
embeddings.py
Lightweight resume-to-job similarity scoring and ranking using TF-IDF cosine
similarity combined with extracted skill overlap (low-memory footprint).
"""

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from nlp import extract_skills


def _compute_scores(resume_text, job_texts):
    """Compute similarity scores in [0.0, 1.0] for each job text against resume_text."""
    if not resume_text or not resume_text.strip() or not job_texts:
        return [0.0] * len(job_texts)

    documents = [resume_text] + [t or "" for t in job_texts]
    try:
        vectorizer = TfidfVectorizer(
            ngram_range=(1, 2),
            stop_words="english",
            sublinear_tf=True,
            lowercase=True,
        )
        matrix = vectorizer.fit_transform(documents)
        tfidf_sims = cosine_similarity(matrix[0:1], matrix[1:])[0].tolist()
    except ValueError:
        tfidf_sims = [0.0] * len(job_texts)

    resume_skills = set(extract_skills(resume_text))
    combined_scores = []
    for job_text, cos_sim in zip(job_texts, tfidf_sims):
        job_skills = set(extract_skills(job_text or ""))
        # Boost TF-IDF cosine (naturally small against short job titles) and blend with skill overlap
        scaled_tfidf = min(max(float(cos_sim), 0.0) * 2.2, 1.0)
        if job_skills:
            skill_overlap = len(resume_skills & job_skills) / len(job_skills)
            score = 0.55 * scaled_tfidf + 0.45 * skill_overlap
        else:
            score = scaled_tfidf
        combined_scores.append(min(max(score, 0.0), 1.0))

    return combined_scores


def similarity_score(resume_text, job_text):
    """Return a 0-100 match percentage between resume_text and job_text."""
    scores = _compute_scores(resume_text, [job_text])
    return round(scores[0] * 100, 2)


def rank_jobs(resume_text, jobs, top_n=10):
    """Rank a list of job dicts by similarity to the resume text."""
    if not jobs:
        return []

    job_texts = [f"{j.get('title', '')} {j.get('description', '')}" for j in jobs]
    scores = _compute_scores(resume_text, job_texts)

    ranked = sorted(zip(jobs, scores), key=lambda x: x[1], reverse=True)

    results = []
    for job, score in ranked[:top_n]:
        job_copy = dict(job)
        job_copy["match_score"] = round(score * 100, 2)
        results.append(job_copy)
    return results
