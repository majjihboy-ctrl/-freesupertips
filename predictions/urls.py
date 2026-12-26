from django.urls import path
from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("tips/<str:tip_type>/", views.tips_list, name="tips_list"),
    path("tips/<str:tip_type>/match/<int:match_id>/", views.match_tips, name="match_tips"),
    path("staff/pick-report/", views.pick_report, name="pick_report"),
    path("staff/multibet-report/", views.multibet_report, name="multibet_report"),
    path("tips/detail/<int:pk>/", views.tip_detail, name="tip_detail"),
    path("match/<int:match_id>/<slug:slug>/", views.match_page, name="match_page"),
    path("football-tips/<slug:first>/", views.tips_page, name="tips_page"),
    path("football-tips/<slug:first>/<slug:second>/", views.tips_page, name="tips_day_market"),
    path("money/", views.money_page, name="money"),
    path("predictions/", views.results, name="calls"),
    path("results/", views.results, name="results"),
    path("how-it-works/", views.how_it_works, name="how_it_works"),
    path("img/team/<int:ext>/", views.team_logo, name="team_logo"),
    path("img/league/<int:ext>/", views.league_logo, name="league_logo"),
    path("accumulator/", views.accumulator, name="accumulator"),
    path("upgrade/", views.upgrade, name="upgrade"),
    path("profile/", views.profile_view, name="profile"),
    path("upgrade/redeem/", views.redeem_vip_code, name="redeem_vip_code"),
    path("register/", views.register, name="register"),
    path("check-email/", views.check_email, name="check_email"),
    path("verify-email/<uidb64>/<token>/", views.verify_email, name="verify_email"),
    path("verify-email/resend/", views.resend_verification, name="resend_verification"),
]