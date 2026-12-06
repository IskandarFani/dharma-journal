from django.db import models


class PublicationReceipt(models.Model):
    submission_id = models.CharField(max_length=32, primary_key=True)
    translation = models.ForeignKey("articles.ArticleTranslation", on_delete=models.CASCADE)
