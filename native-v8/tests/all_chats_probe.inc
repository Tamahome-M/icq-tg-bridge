    static void allChatsProbe(Window &w) {
        std::map<uint32_t, ChatState> previousChats;
        previousChats.swap(w.chats_);
        const std::vector<ContactRecord> previousContacts = w.contacts_;
        const std::vector<uint32_t> previousOrder = w.openChatOrder_;
        ContactRecord late, alpha, beta, live, gamma;
        late.uin = 790041; late.name = "Late";
        alpha.uin = 790042; alpha.name = "Alpha";
        beta.uin = 790043; beta.name = "Beta";
        live.uin = 790044; live.name = "New arrival";
        gamma.uin = 790045; gamma.name = "Gamma";
        w.contacts_.push_back(late);
        w.contacts_.push_back(live);
        w.chats_[late.uin].unread = 2;
        View catalogue(View::Menu, uiText("Все чаты"));
        catalogue.context = "all-chats";
        w.refreshAllChats(catalogue);
        w.push(catalogue);
        View &v = w.view();
        require(v.rows.size() == 1 && v.rows[0].uin == late.uin,
                "all chats pins a local unread peer before its directory page arrives");
        Event first(Event::Chats);
        first.requestId = v.request = 790051;
        first.contacts.push_back(alpha);
        first.contacts.push_back(beta);
        first.more = true;
        first.offset = 2;
        w.consume(first);
        require(v.offset == 2 && v.rows.size() == 4 && v.rows.back().action == "chats-more",
                "local pinned rows do not affect the server cursor or More action");
        v.selected = 1;
        w.chats_[beta.uin].loaded = true;
        w.incoming(message(beta.uin, 8021, true));
        require(v.rows[0].uin == late.uin && v.rows[1].uin == beta.uin &&
                    v.rows[v.selected].uin == alpha.uin && v.rows.back().action == "chats-more",
                "live arrival moves the chat above read peers and retains selection by UIN");
        v.selected = v.rows.size() - 1;
        w.chats_[live.uin].loaded = true;
        w.incoming(message(live.uin, 8022, true));
        require(v.rows.size() == 5 && v.rows[2].uin == live.uin &&
                    v.rows[v.selected].action == "chats-more",
                "unpaged live peer appears immediately without moving focus off More");
        Event next(Event::Chats);
        next.requestId = v.request = 790052;
        next.contacts.push_back(late);
        next.contacts.push_back(gamma);
        next.contacts.push_back(alpha);
        next.offset = 5;
        w.consume(next);
        require(v.rows.size() == 5 && v.rows[0].uin == late.uin &&
                    v.rows[3].uin == alpha.uin && v.rows[v.selected].uin == gamma.uin &&
                    !v.more && v.offset == 5,
                "final directory page merges duplicate peers and focuses the first new result");
        v.selected = 3;
        for (unsigned page = 0; page < 11; ++page) {
            Event batch(Event::Chats);
            batch.requestId = v.request = 790060 + page;
            for (unsigned j = 0; j < 20; ++j) {
                ContactRecord peer;
                peer.uin = 800000 + page * 20 + j;
                peer.name = "Directory contact";
                batch.contacts.push_back(peer);
            }
            batch.offset = 5 + (page + 1) * 20;
            batch.more = true;
            w.consume(batch);
        }
        require(v.rows.size() == 204 && v.rows[v.selected].uin == alpha.uin &&
                    v.rows[0].uin == late.uin && v.rows[202].uin == 800219 &&
                    v.rows.back().action == "chats-more" && v.offset == 225,
                "long directory retains 200 read rows, all unread peers, focus and pagination");
        w.stack_.pop_back();
        w.contacts_ = previousContacts;
        w.openChatOrder_ = previousOrder;
        previousChats.swap(w.chats_);
        w.update();
    }
