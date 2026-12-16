from django.urls import path

from . import history, views, views_admin

scope = "w/<int:workspace>/"
record = scope + "product/<uuid:item_id>/"
chat = scope + "assistant/<uuid:conversation_id>/"
urlpatterns = [
    path("", views.home, name="home"),
    path(scope, views.overview_view, name="overview"),
    path(scope + "catalogue/", views.catalogue_view, name="catalogue"),
    path(scope + "compare/", views.compare_view, name="compare"),
    path(scope + "queue/", views.queue_view, name="queue"),
    path(scope + "activity/", views.activity_view, name="activity"),
    path(scope + "excel/", views.transfers_view, name="transfers"),
    path(scope + "new/", views.new, name="new"),
    path(record + "releases/<int:number>/", history.released_snapshot, name="released_snapshot"),
    path(record, views.item, name="item"),
    path(record + "save/", views.save, name="save"),
    path(record + "submit/", views.submit, name="submit"),
    path(record + "decision/", views.review, name="review"),
    path(record + "publish/", views.publish, name="publish"),
    path(record + "governance/", views.governance, name="governance"),
    path(scope + "import/", views.upload, name="import"),
    path(scope + "import/<uuid:batch_id>/", views.preview, name="preview"),
    path(scope + "export/<uuid:export_id>/file/", views.download, name="download"),
    path(scope + "export/<uuid:export_id>/reconcile/", views.reconcile, name="reconcile"),
    path(scope + "assistant/", views.assistant, name="assistant"),
    path(chat, views.conversation, name="conversation"),
    path(chat + "message/", views.conversation_message, name="conversation_message"),
    path(chat + "switch/", views.conversation_switch, name="conversation_switch"),
    path(chat + "decide/", views.conversation_decide, name="conversation_decide"),
    path(scope + "knowledge/", views_admin.knowledge_view, name="knowledge"),
    path(scope + "knowledge/<slug:action>/", views_admin.knowledge_action, name="knowledge_action"),
    path(scope + "team/", views_admin.team_view, name="team"),
    path(scope + "setup/families/new/", views_admin.family_editor, name="family_new"),
    path(scope + "setup/families/<slug:key>/", views_admin.family_editor, name="family_edit"),
    path(scope + "setup/export-profiles/", views_admin.export_profiles_view, name="export_profiles"),
    path(scope + "setup/", views_admin.onboarding_view, name="onboarding"),
    path(scope + "setup/import/<uuid:batch_id>/", views_admin.onboarding_view, name="onboarding_batch"),
    path(scope + "supplier-documents/", views_admin.sources_view, name="sources"),
    path(scope + "supplier-documents/<uuid:document_id>/", views_admin.sources_view, name="source"),
]
