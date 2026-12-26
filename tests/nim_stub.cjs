// Offline fixture. Only used inside a disposable copy of the bridge.
const { EventEmitter } = require("node:events");
const assert = require("node:assert/strict");

class NIMClient {
  init(key, folder) { return Boolean(key && folder); }
  initEventHandlers() {}
  async login(key, account, token) {
    assert.equal(account, "fake-self");
    assert.equal(token, "mock-token");
    return [{ res_code_: 200 }];
  }
}
class NIMPlugin {
  initEventHandlers() {}
  async chatRoomRequestEnterAsync(room) {
    assert.equal(room, 123456);
    return [200, "mock-entry"];
  }
}
class ChatRoom extends EventEmitter {
  init() { return true; }
  initEventHandlers() {}
  enter(room, ticket, info) {
    assert.equal(ticket, "mock-entry");
    assert.equal(info.values_.nick, "机器人");
    setImmediate(() => {
      this.emit("enter", room, 5, 200);
      const incoming = { msg_type_: 0, from_id_: "202", msg_attach_: "这首歌真好听",
                         client_msg_id_: "test-incoming", timetag_: Date.now() };
      this.emit("receiveMsg", room + 1, incoming);
      this.emit("receiveMsgs", room, [incoming]);
      this.emit("receiveMsg", room, incoming);
    });
    return true;
  }
  async updateMyRoomRoleAsync() {}
  sendMsg(room, payload) {
    const ext = JSON.parse(payload.msg_setting_.ext_);
    assert.equal(ext.clientExt.roomId, "R001");
    assert.equal(ext.clientExt.clientMsgId, payload.client_msg_id_);
    assert.equal(ext.clientExt.bizType, "listenTogether");
    assert.equal(payload.msg_type_, 0);
    setImmediate(() => {
      const code = payload.msg_attach_ === "拒收" ? 403 : 200;
      this.emit("sendMsg", room, code, payload);
      this.emit("receiveMsg", room, { ...payload, from_id_: "fake-self", timetag_: Date.now() });
      if (payload.msg_attach_ === "断线") this.emit("linkCondition", room, 2);
    });
    return true;
  }
  exit() {}
}
module.exports = { NIMClient, NIMPlugin, ChatRoom };
