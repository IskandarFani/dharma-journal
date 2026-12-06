from django.db import models


class PublicationReceipt(models.Model):
    submission_id = models.CharField(max_length=32, primary_key=True)
    translation = models.ForeignKey("articles.ArticleTranslation", on_delete=models.CASCADE)


class EditorialPreview(models.Model):
    token = models.CharField(max_length=64, primary_key=True)
    expires_at = models.DateTimeField(db_index=True)
    content = models.JSONField()


class EditorialRevision(models.Model):
    article = models.OneToOneField("articles.Article", on_delete=models.CASCADE)
    language = models.CharField(max_length=2)
    saved_at = models.DateTimeField()
    article_updated_at = models.DateTimeField()
    content = models.JSONField()
